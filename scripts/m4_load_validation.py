#!/usr/bin/env python3
"""Run the bounded real-media portion of the M4-05 load matrix.

The target-host run admits four 15-second H3 jobs together, requires all four
fixed workers to be BUSY, and waits for all four results to accumulate in the
Gateway RAM store before any download starts.  It then exercises a deliberately
slow reader, an interrupted reader followed by a from-byte-zero retry, normal
downloads, ffprobe, ACK -> 410, host/GPU/RSS sampling, and persistent/RAM I/O
inventory cleanup.  Output contains aggregate metrics only.

The deterministic 1/2/4 and continuous-20 control-plane matrix lives in the
pytest suite so this expensive target run does not repeatedly cold-load the
same 42GB model set merely to retest scheduler bookkeeping.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.auth import CredentialStore, issue_credential
from app.core.config import ComfyModelVariant, Environment, RuntimeSettings, WorkerBackend
from app.core.job_registry import JobState
from app.core.memory_pressure import MemoryPressureLevel, read_effective_memory_sample
from app.main import create_app
from scripts.m2_real_validation import (
    ValidationFailure,
    _persistent_inventory,
    _probe_mp4,
    _sample_process_memory,
)
from scripts.m4_worker_warmup import _ram_inventory


EXPECTED_WORKERS = frozenset(f"comfy-worker-{index}" for index in range(4))
TERMINAL_STATES = frozenset({"READY", "FAILED", "CANCELLED"})


@dataclass(slots=True)
class _ResourcePeaks:
    minimum_available_bytes: int
    peak_gpu_memory_mib: int = 0
    peak_worker_rss_mib: int = 0
    peak_busy_workers: int = 0
    highest_pressure: MemoryPressureLevel = MemoryPressureLevel.NORMAL


_PRESSURE_SEVERITY = {
    MemoryPressureLevel.NORMAL: 0,
    MemoryPressureLevel.PRESSURE: 1,
    MemoryPressureLevel.CRITICAL: 2,
    MemoryPressureLevel.EMERGENCY: 3,
}


async def _create_job(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    seed: int,
) -> str:
    response = await client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": secrets.token_hex(16)},
        json={
            "mode": "t2v",
            "prompt": (
                "One polished glass sphere rests on dark stone while a soft band "
                "of light moves slowly across it; locked camera, stable geometry."
            ),
            "width": 768,
            "height": 768,
            "duration_seconds": 15,
            "steps": 1,
            "seed": seed,
            "audio": False,
        },
    )
    body = response.json()
    if response.status_code != 201 or not isinstance(body.get("job_id"), str):
        raise ValidationFailure("M4_LOAD_CREATE_FAILED")
    job_id = body["job_id"]
    submitted = await client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
    if submitted.status_code not in {200, 202}:
        raise ValidationFailure("M4_LOAD_SUBMIT_FAILED")
    return job_id


async def _sample_resources(app: Any, stop: asyncio.Event, peaks: _ResourcePeaks) -> None:
    while not stop.is_set():
        sample = read_effective_memory_sample()
        gpu_mib, rss_mib = await asyncio.to_thread(_sample_process_memory)
        scheduler = await app.state.scheduler.snapshot()
        busy = sum(worker.job_id is not None for worker in scheduler.workers)
        pressure = app.state.memory_pressure.level
        peaks.minimum_available_bytes = min(
            peaks.minimum_available_bytes,
            sample.available_bytes,
        )
        peaks.peak_gpu_memory_mib = max(peaks.peak_gpu_memory_mib, gpu_mib)
        peaks.peak_worker_rss_mib = max(peaks.peak_worker_rss_mib, rss_mib)
        peaks.peak_busy_workers = max(peaks.peak_busy_workers, busy)
        if _PRESSURE_SEVERITY[pressure] > _PRESSURE_SEVERITY[peaks.highest_pressure]:
            peaks.highest_pressure = pressure
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            continue


async def _slow_read(app: Any, owner_id: str, job_id: str) -> bytes:
    reader = await app.state.registry.open_result(owner_id, job_id)
    media = bytearray()
    async for chunk in reader.iter_chunks():
        media.extend(chunk)
        await asyncio.sleep(0.01)
    return bytes(media)


async def _interrupt_read(app: Any, owner_id: str, job_id: str) -> None:
    reader = await app.state.registry.open_result(owner_id, job_id)
    stream = reader.iter_chunks()
    try:
        first = await anext(stream)
        if not first:
            raise ValidationFailure("M4_INTERRUPTED_DOWNLOAD_EMPTY")
    finally:
        await stream.aclose()
    if not reader.closed:
        raise ValidationFailure("M4_INTERRUPTED_DOWNLOAD_NOT_CLOSED")
    snapshot = await app.state.registry.get_owned(owner_id, job_id)
    if snapshot.state is not JobState.READY:
        raise ValidationFailure("M4_INTERRUPTED_DOWNLOAD_CHANGED_STATE")


async def _download_api(
    client: AsyncClient,
    headers: dict[str, str],
    job_id: str,
) -> bytes:
    response = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
    if (
        response.status_code != 200
        or response.headers.get("cache-control") != "no-store"
        or response.headers.get("accept-ranges") != "none"
    ):
        raise ValidationFailure("M4_LOAD_DOWNLOAD_FAILED")
    return response.content


async def _validate_and_ack(
    client: AsyncClient,
    headers: dict[str, str],
    job_id: str,
    result: dict[str, Any],
    media: bytes,
) -> int:
    digest = hashlib.sha256(media).hexdigest()
    if (
        not media
        or len(media) != result.get("size_bytes")
        or digest != result.get("sha256")
        or result.get("storage_mode") != "memory"
    ):
        raise ValidationFailure("M4_LOAD_RESULT_INTEGRITY_FAILED")
    await asyncio.to_thread(_probe_mp4, media, width=768, height=768, audio=False)
    ack = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=headers,
        json={"size_bytes": len(media)},
    )
    if ack.status_code != 200:
        raise ValidationFailure("M4_LOAD_ACK_FAILED")
    gone = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
    if gone.status_code != 410:
        raise ValidationFailure("M4_LOAD_ACK_NOT_PURGED")
    return len(media)


async def _run(timeout_seconds: float) -> dict[str, Any]:
    before_persistent = _persistent_inventory()
    before_ram = _ram_inventory()
    initial_sample = read_effective_memory_sample()
    peaks = _ResourcePeaks(minimum_available_bytes=initial_sample.available_bytes)
    issued = issue_credential(kid="m4-load", owner_id="internal-research")
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            worker_backend=WorkerBackend.COMFY,
            comfy_model_variant=ComfyModelVariant.FP8_SCALED,
            comfy_port=8188,
            comfy_worker_count=4,
            request_rate_capacity=10_000,
            request_rate_refill_per_second=10_000.0,
        ),
        credential_store=CredentialStore([issued.record]),
        memory_sampler=read_effective_memory_sample,
    )
    headers = {"Authorization": f"Bearer {issued.token.get_secret_value()}"}
    owner_id = "internal-research"
    started = time.monotonic()
    stop_sampler = asyncio.Event()
    sampler_task: asyncio.Task[None] | None = None
    result_sizes: list[int] = []
    observed_workers: set[str] = set()

    async with app.router.lifespan_context(app):
        sampler_task = asyncio.create_task(
            _sample_resources(app, stop_sampler, peaks),
            name="m4-load-resource-sampler",
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://m4-load",
                timeout=None,
            ) as client:
                jobs = [
                    await _create_job(client, headers, seed=20260840 + index)
                    for index in range(4)
                ]
                deadline = time.monotonic() + timeout_seconds
                terminal: dict[str, dict[str, Any]] = {}
                while time.monotonic() < deadline and len(terminal) < 4:
                    snapshot = await app.state.scheduler.snapshot()
                    observed_workers.update(
                        worker.worker_id
                        for worker in snapshot.workers
                        if worker.job_id is not None
                    )
                    for job_id in jobs:
                        if job_id in terminal:
                            continue
                        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
                        if response.status_code != 200:
                            raise ValidationFailure("M4_LOAD_QUERY_FAILED")
                        body = response.json()
                        if body.get("state") in TERMINAL_STATES:
                            terminal[job_id] = body
                    await asyncio.sleep(0.5)

                if len(terminal) != 4 or observed_workers != EXPECTED_WORKERS:
                    raise ValidationFailure("M4_LOAD_FOUR_SLOT_FAILED")
                if any(terminal[job_id].get("state") != "READY" for job_id in jobs):
                    raise ValidationFailure("M4_LOAD_NOT_READY")
                ready_count = 0
                for job_id in jobs:
                    if (
                        await app.state.registry.get_owned(owner_id, job_id)
                    ).state is JobState.READY:
                        ready_count += 1
                if ready_count != 4:
                    raise ValidationFailure("M4_READY_ACCUMULATION_FAILED")

                slow_media = await _slow_read(app, owner_id, jobs[0])
                result_sizes.append(
                    await _validate_and_ack(
                        client,
                        headers,
                        jobs[0],
                        terminal[jobs[0]]["result"],
                        slow_media,
                    )
                )
                slow_media = b""

                await _interrupt_read(app, owner_id, jobs[1])
                for job_id in jobs[1:]:
                    media = await _download_api(client, headers, job_id)
                    result_sizes.append(
                        await _validate_and_ack(
                            client,
                            headers,
                            job_id,
                            terminal[job_id]["result"],
                            media,
                        )
                    )
                    media = b""
        finally:
            stop_sampler.set()
            if sampler_task is not None:
                await sampler_task

    if before_ram != _ram_inventory():
        raise ValidationFailure("M4_LOAD_RAM_IO_NOT_CLEAN")
    if before_persistent != _persistent_inventory():
        raise ValidationFailure("M4_LOAD_PERSISTENT_DIFF_DETECTED")
    if peaks.peak_busy_workers != 4:
        raise ValidationFailure("M4_LOAD_CONCURRENCY_NOT_OBSERVED")
    if peaks.highest_pressure is not MemoryPressureLevel.NORMAL:
        raise ValidationFailure("M4_LOAD_MEMORY_PRESSURE_TRIGGERED")
    return {
        "status": "PASS",
        "workers": 4,
        "jobs": 4,
        "duration_seconds": 15,
        "ready_peak": 4,
        "slow_download": "PASS",
        "interrupted_download_retry": "PASS",
        "result_bytes": result_sizes,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "minimum_available_gib": round(peaks.minimum_available_bytes / 1024**3, 2),
        "peak_gpu_memory_mib": peaks.peak_gpu_memory_mib,
        "peak_worker_rss_mib": peaks.peak_worker_rss_mib,
        "memory_pressure": peaks.highest_pressure.value,
        "persistent_diff": "PASS",
        "ram_io_cleanup": "PASS",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout-seconds", type=float, default=7200.0)
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args.timeout_seconds))
    except Exception:
        print('{"status":"FAIL","code":"M4_LOAD_VALIDATION_FAILED"}')
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
