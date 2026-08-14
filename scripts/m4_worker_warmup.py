#!/usr/bin/env python3
"""Run one bounded real H3 warm-up on each fixed M4 worker.

Four 768p/5-second/1-step T2V jobs are admitted together. The script observes
all four distinct scheduler slots BUSY, keeps MP4s in Gateway/client RAM,
validates each via ffprobe, ACKs them, and checks Worker/persistent inventories.
This is a topology warm-up, not the M4-05 sustained load or fault matrix.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.auth import CredentialStore, issue_credential
from app.core.config import ComfyModelVariant, Environment, RuntimeSettings, WorkerBackend
from app.main import create_app
from scripts.m2_real_validation import ValidationFailure, _persistent_inventory, _probe_mp4


RAM_ROOTS = tuple(Path(f"/dev/shm/h3-private-worker{index}") for index in range(4))


def _ram_inventory() -> tuple[tuple[int, str, int], ...]:
    entries: list[tuple[int, str, int]] = []
    for slot, root in enumerate(RAM_ROOTS):
        for child in ("input", "output", "temp", "user"):
            directory = root / child
            if not directory.is_dir():
                raise ValidationFailure("M4_RAM_DIRECTORY_MISSING")
            for path in directory.rglob("*"):
                if path.is_file():
                    entries.append((slot, str(path.relative_to(root)), path.stat().st_size))
    return tuple(sorted(entries))


async def _create(client: AsyncClient, headers: dict[str, str], seed: int) -> str:
    response = await client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": secrets.token_hex(16)},
        json={
            "mode": "t2v",
            "prompt": "A calm geometric light pattern moves slowly; stable camera.",
            "width": 768,
            "height": 768,
            "duration_seconds": 5,
            "steps": 1,
            "seed": seed,
            "audio": False,
        },
    )
    if response.status_code != 201 or not isinstance(response.json().get("job_id"), str):
        raise ValidationFailure("M4_CREATE_FAILED")
    job_id = response.json()["job_id"]
    submitted = await client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
    if submitted.status_code not in {200, 202}:
        raise ValidationFailure("M4_SUBMIT_FAILED")
    return job_id


async def _run(timeout_seconds: float) -> dict[str, Any]:
    before_persistent = _persistent_inventory()
    before_ram = _ram_inventory()
    issued = issue_credential(kid="m4-warmup", owner_id="internal-research")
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
    )
    headers = {"Authorization": f"Bearer {issued.token.get_secret_value()}"}
    started = time.monotonic()
    result_sizes: list[int] = []
    observed_workers: set[str] = set()
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m4-warmup",
            timeout=None,
        ) as client:
            jobs = [await _create(client, headers, 20260820 + index) for index in range(4)]
            deadline = time.monotonic() + timeout_seconds
            terminal: dict[str, dict[str, Any]] = {}
            while time.monotonic() < deadline and len(terminal) < 4:
                snapshot = await app.state.scheduler.snapshot()
                observed_workers.update(
                    worker.worker_id for worker in snapshot.workers if worker.job_id is not None
                )
                for job_id in jobs:
                    if job_id in terminal:
                        continue
                    response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
                    if response.status_code != 200:
                        raise ValidationFailure("M4_QUERY_FAILED")
                    body = response.json()
                    if body.get("state") in {"READY", "FAILED", "CANCELLED"}:
                        terminal[job_id] = body
                await asyncio.sleep(0.5)
            if len(terminal) != 4 or observed_workers != {
                f"comfy-worker-{index}" for index in range(4)
            }:
                raise ValidationFailure("M4_FOUR_SLOT_EXECUTION_FAILED")
            for job_id in jobs:
                if terminal[job_id].get("state") != "READY":
                    raise ValidationFailure("M4_WARMUP_NOT_READY")
                result = terminal[job_id].get("result")
                downloaded = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
                media = downloaded.content
                digest = hashlib.sha256(media).hexdigest()
                if (
                    downloaded.status_code != 200
                    or not isinstance(result, dict)
                    or len(media) != result.get("size_bytes")
                    or digest != result.get("sha256")
                ):
                    raise ValidationFailure("M4_RESULT_INTEGRITY_FAILED")
                await asyncio.to_thread(_probe_mp4, media, width=768, height=768, audio=False)
                ack = await client.post(
                    f"/v1/jobs/{job_id}/ack",
                    headers=headers,
                    json={"size_bytes": len(media)},
                )
                if ack.status_code != 200:
                    raise ValidationFailure("M4_ACK_FAILED")
                result_sizes.append(len(media))
                media = b""
    if before_ram != _ram_inventory():
        raise ValidationFailure("M4_RAM_IO_NOT_CLEAN")
    if before_persistent != _persistent_inventory():
        raise ValidationFailure("M4_PERSISTENT_DIFF_DETECTED")
    return {
        "status": "PASS",
        "workers": 4,
        "worker_ids": 4,
        "jobs": 4,
        "result_bytes": result_sizes,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "persistent_diff": "PASS",
        "ram_io_cleanup": "PASS",
    }


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout-seconds", type=float, default=3600.0)
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args.timeout_seconds))
    except Exception:
        print('{"status":"FAIL","code":"M4_WARMUP_FAILED"}')
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
