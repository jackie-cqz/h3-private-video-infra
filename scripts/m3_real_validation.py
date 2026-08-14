#!/usr/bin/env python3
"""Run the real single-card M3 I2V path without persisting generated media.

The reference image is a client-side file (a tmpfs path is recommended).  The
Gateway receives its raw bytes into RAM, the fixed I2V workflow consumes them
through ``PrivateMemoryAssetLoad``, and successful MP4 bytes are probed from
RAM and ACKed.  Only content-free measurements are printed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.m2_real_validation import (
    CaseResult,
    ValidationFailure,
    _build_app,
    _persistent_inventory,
    _probe_mp4,
    _ram_io_inventory,
    _wait_terminal,
)


def _read_image(path: Path) -> bytes:
    try:
        resolved = path.resolve(strict=True)
        size = resolved.stat().st_size
        if not resolved.is_file() or not 1 <= size <= 32 * 1024 * 1024:
            raise ValidationFailure("REFERENCE_IMAGE_INVALID")
        return resolved.read_bytes()
    except ValidationFailure:
        raise
    except OSError:
        raise ValidationFailure("REFERENCE_IMAGE_INVALID") from None


async def _create_i2v(
    client: AsyncClient,
    headers: dict[str, str],
    image: bytes,
    *,
    width: int,
    height: int,
    duration_seconds: int,
    steps: int,
    audio: bool,
    seed: int,
) -> str:
    response = await client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": secrets.token_hex(16)},
        json={
            "mode": "i2v",
            "prompt": (
                "The composition remains stable while the subject makes a slow, "
                "natural movement. Fine texture, coherent geometry, realistic "
                "lighting, one continuous shot."
            ),
            "width": width,
            "height": height,
            "duration_seconds": duration_seconds,
            "steps": steps,
            "seed": seed,
            "audio": audio,
        },
    )
    if response.status_code != 201:
        raise ValidationFailure("I2V_CREATE_FAILED")
    document = response.json()
    job_id = document.get("job_id")
    assets = document.get("assets")
    if not isinstance(job_id, str) or not isinstance(assets, list) or len(assets) != 1:
        raise ValidationFailure("I2V_CREATE_INVALID")
    slot = assets[0]
    asset_id = slot.get("asset_id") if isinstance(slot, dict) else None
    if not isinstance(asset_id, str) or slot.get("role") != "input_image":
        raise ValidationFailure("I2V_CREATE_INVALID")
    uploaded = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **headers,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": hashlib.sha256(image).hexdigest(),
        },
        content=image,
    )
    if uploaded.status_code != 200:
        raise ValidationFailure("I2V_UPLOAD_FAILED")
    submitted = await client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
    if submitted.status_code not in {200, 202}:
        raise ValidationFailure("I2V_SUBMIT_FAILED")
    return job_id


async def _success_case(
    client: AsyncClient,
    headers: dict[str, str],
    image: bytes,
    *,
    name: str,
    width: int,
    height: int,
    duration_seconds: int,
    steps: int,
    audio: bool,
    timeout_seconds: float,
) -> CaseResult:
    started = time.monotonic()
    job_id = await _create_i2v(
        client,
        headers,
        image,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        steps=steps,
        audio=audio,
        seed=20260813,
    )
    terminal, peak_gpu, peak_rss = await _wait_terminal(
        client, job_id, headers, timeout_seconds=timeout_seconds
    )
    if terminal.get("state") != "READY":
        error = terminal.get("error")
        code = error.get("code") if isinstance(error, dict) else "UNKNOWN"
        raise ValidationFailure(f"I2V_NOT_READY:{code}")
    result = terminal.get("result")
    downloaded = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
    media = downloaded.content
    digest = hashlib.sha256(media).hexdigest()
    if (
        downloaded.status_code != 200
        or not isinstance(result, dict)
        or len(media) != result.get("size_bytes")
        or digest != result.get("sha256")
        or downloaded.headers.get("x-content-sha256") != digest
        or downloaded.headers.get("cache-control") != "no-store"
    ):
        raise ValidationFailure("I2V_RESULT_INTEGRITY_FAILED")
    await asyncio.to_thread(
        _probe_mp4, media, width=width, height=height, audio=audio
    )
    ack = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=headers,
        json={"size_bytes": len(media)},
    )
    if ack.status_code != 200:
        raise ValidationFailure("I2V_ACK_FAILED")
    size = len(media)
    media = b""
    if (await client.get(f"/v1/jobs/{job_id}", headers=headers)).status_code != 410:
        raise ValidationFailure("I2V_PURGE_NOT_VISIBLE")
    return CaseResult(
        case=name,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        steps=steps,
        audio=audio,
        elapsed_seconds=round(time.monotonic() - started, 3),
        result_bytes=size,
        peak_gpu_memory_mib=peak_gpu,
        peak_worker_rss_mib=peak_rss,
    )


async def _cancel_case(
    client: AsyncClient,
    headers: dict[str, str],
    image: bytes,
    *,
    timeout_seconds: float,
) -> None:
    job_id = await _create_i2v(
        client,
        headers,
        image,
        width=768,
        height=768,
        duration_seconds=15,
        steps=20,
        audio=False,
        seed=20260814,
    )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code != 200:
            raise ValidationFailure("I2V_CANCEL_QUERY_FAILED")
        state = response.json().get("state")
        if state in {"RUNNING", "ENCODING"}:
            break
        if state in {"READY", "FAILED", "CANCELLED"}:
            raise ValidationFailure("I2V_CANCEL_TARGET_FINISHED_EARLY")
        await asyncio.sleep(0.25)
    else:
        raise ValidationFailure("I2V_CANCEL_TARGET_TIMEOUT")
    deleted = await client.delete(f"/v1/jobs/{job_id}", headers=headers)
    if deleted.status_code != 204:
        raise ValidationFailure("I2V_CANCEL_DELETE_FAILED")
    for _ in range(240):
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code == 410:
            return
        if response.status_code == 200 and response.json().get("state") == "CANCELLED":
            return
        await asyncio.sleep(0.25)
    raise ValidationFailure("I2V_CANCEL_NOT_TERMINAL")


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    # This client-side read happens before the Gateway lifespan starts.  Keep
    # it synchronous: Python 3.13 can strand a default-executor waiter when a
    # very short failing filesystem task exits during loop shutdown.
    image = _read_image(args.image)
    before_persistent = _persistent_inventory()
    before_ram = _ram_io_inventory()
    app, headers = _build_app()
    cases = [("i2v-square", 768, 768, 5, args.quality_steps, False)]
    if args.full:
        cases.extend(
            [
                ("i2v-square-audio", 768, 768, 10, 1, True),
                ("i2v-square", 768, 768, 15, 1, False),
            ]
        )
    results: list[CaseResult] = []
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m3-validation",
            timeout=None,
        ) as client:
            capabilities = await client.get("/v1/capabilities", headers=headers)
            if capabilities.status_code != 200 or "i2v" not in capabilities.json().get(
                "modes", []
            ):
                raise ValidationFailure("I2V_CAPABILITY_MISSING")
            for case in cases:
                results.append(
                    await _success_case(
                        client,
                        headers,
                        image,
                        name=case[0],
                        width=case[1],
                        height=case[2],
                        duration_seconds=case[3],
                        steps=case[4],
                        audio=case[5],
                        timeout_seconds=args.timeout_seconds,
                    )
                )
            if args.full:
                await _cancel_case(
                    client,
                    headers,
                    image,
                    timeout_seconds=args.timeout_seconds,
                )
    image = b""
    if before_ram != _ram_io_inventory():
        raise ValidationFailure("I2V_WORKER_RAM_IO_NOT_CLEAN")
    if before_persistent != _persistent_inventory():
        raise ValidationFailure("I2V_PERSISTENT_FILE_DIFF_DETECTED")
    return {
        "status": "PASS",
        "profile": "compatibility_fp8",
        "cases": [asdict(result) for result in results],
        "cancel": "PASS" if args.full else "NOT_RUN",
        "persistent_diff": "PASS",
        "ram_io_cleanup": "PASS",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", type=Path, required=True)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--quality-steps", type=int, default=4, choices=range(1, 101))
    parser.add_argument("--timeout-seconds", type=float, default=3600.0)
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args))
    except ValidationFailure as exc:
        print(json.dumps({"status": "FAIL", "code": str(exc)}, sort_keys=True))
        return 1
    except Exception:
        print(json.dumps({"status": "FAIL", "code": "INTERNAL_VALIDATION_ERROR"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
