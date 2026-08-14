#!/usr/bin/env python3
"""Run the real single-card M2 acceptance path without persisting user content.

The script assumes the pinned ComfyUI Worker is already listening on loopback.
It runs the Gateway in-process, keeps generated media in RAM, probes MP4 bytes
through ffprobe stdin, ACKs successful results, and emits only content-free
metrics.  It is intentionally not part of the normal unit-test suite because
it requires the locked H3 models and one A100.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.auth import CredentialStore, issue_credential
from app.core.config import (
    ComfyModelVariant,
    Environment,
    RuntimeSettings,
    WorkerBackend,
)
from app.main import create_app


COMFY_ROOT = ROOT / ".m2_runtime" / "ComfyUI"
RAM_ROOT = Path("/dev/shm/h3-private-worker0")
TERMINAL_STATES = frozenset({"READY", "FAILED", "CANCELLED"})


class ValidationFailure(RuntimeError):
    """A stable validation failure that contains no user content."""


@dataclass(slots=True)
class CaseResult:
    case: str
    width: int
    height: int
    duration_seconds: int
    steps: int
    audio: bool
    elapsed_seconds: float
    result_bytes: int
    peak_gpu_memory_mib: int
    peak_worker_rss_mib: int


def _persistent_inventory() -> tuple[tuple[str, int], ...]:
    """Inventory non-model Comfy files without reading content or hashes."""

    entries: list[tuple[str, int]] = []
    for directory, names, files in os.walk(COMFY_ROOT):
        relative_directory = Path(directory).relative_to(COMFY_ROOT)
        names[:] = [
            name
            for name in names
            if name not in {".git", "models", "__pycache__", ".pytest_cache"}
        ]
        if any(part in {".git", "models", "__pycache__", ".pytest_cache"} for part in relative_directory.parts):
            continue
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValidationFailure("PERSISTENT_INVENTORY_SYMLINK")
            entries.append((str(path.relative_to(COMFY_ROOT)), path.stat().st_size))
    return tuple(sorted(entries))


def _ram_io_inventory() -> tuple[tuple[str, int], ...]:
    entries: list[tuple[str, int]] = []
    for child in ("input", "output", "temp", "user"):
        root = RAM_ROOT / child
        if not root.exists():
            raise ValidationFailure("WORKER_RAM_DIRECTORY_MISSING")
        for path in root.rglob("*"):
            if path.is_file():
                entries.append((str(path.relative_to(RAM_ROOT)), path.stat().st_size))
    return tuple(sorted(entries))


def _sample_process_memory() -> tuple[int, int]:
    """Return aggregate GPU MiB and GPU-process RSS MiB without identifiers."""

    try:
        query = subprocess.run(
            (
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationFailure("GPU_METRICS_UNAVAILABLE") from exc
    if query.returncode != 0:
        raise ValidationFailure("GPU_METRICS_UNAVAILABLE")
    gpu_mib = 0
    rss_kib = 0
    for raw in query.stdout.splitlines():
        fields = [field.strip() for field in raw.split(",")]
        if len(fields) != 2 or not all(field.isdigit() for field in fields):
            continue
        pid, used = (int(field) for field in fields)
        gpu_mib += used
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss_kib += int(line.split()[1])
                    break
        except (OSError, ValueError):
            continue
    return gpu_mib, rss_kib // 1024


def _probe_mp4(media: bytes, *, width: int, height: int, audio: bool) -> None:
    try:
        result = subprocess.run(
            (
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                "pipe:0",
            ),
            input=media,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
        document = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        raise ValidationFailure("FFPROBE_FAILED") from exc
    if result.returncode != 0 or not isinstance(document, dict):
        raise ValidationFailure("FFPROBE_FAILED")
    streams = document.get("streams")
    if not isinstance(streams, list):
        raise ValidationFailure("FFPROBE_INVALID")
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(videos) != 1 or len(audios) != int(audio):
        raise ValidationFailure("FFPROBE_STREAM_MISMATCH")
    video = videos[0]
    if (
        video.get("codec_name") != "h264"
        or video.get("pix_fmt") != "yuv420p"
        or video.get("width") != width
        or video.get("height") != height
        or video.get("r_frame_rate") != "24/1"
    ):
        raise ValidationFailure("FFPROBE_VIDEO_MISMATCH")
    if audio:
        stream = audios[0]
        if (
            stream.get("codec_name") != "aac"
            or stream.get("sample_rate") != "32000"
            or stream.get("channels") != 2
        ):
            raise ValidationFailure("FFPROBE_AUDIO_MISMATCH")
    tags = document.get("format", {}).get("tags", {})
    if isinstance(tags, dict) and any(
        key.lower() in {"comment", "description", "title"} for key in tags
    ):
        raise ValidationFailure("MP4_METADATA_PRESENT")


def _extract_quality_frame(media: bytes, destination: Path) -> None:
    try:
        resolved_parent = destination.parent.resolve(strict=True)
    except OSError as exc:
        raise ValidationFailure("QUALITY_FRAME_PATH_INVALID") from exc
    if (
        resolved_parent != Path("/dev/shm").resolve(strict=True)
        or destination.exists()
        or destination.is_symlink()
        or not destination.name.endswith(".png")
    ):
        raise ValidationFailure("QUALITY_FRAME_PATH_INVALID")
    try:
        result = subprocess.run(
            (
                "ffmpeg",
                "-v",
                "error",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-f",
                "image2",
                str(destination),
            ),
            input=media,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationFailure("QUALITY_FRAME_EXTRACTION_FAILED") from exc
    if result.returncode != 0 or not destination.is_file():
        raise ValidationFailure("QUALITY_FRAME_EXTRACTION_FAILED")


async def _wait_terminal(
    client: AsyncClient,
    job_id: str,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> tuple[dict[str, Any], int, int]:
    deadline = time.monotonic() + timeout_seconds
    peak_gpu = peak_rss = 0
    while time.monotonic() < deadline:
        gpu_mib, rss_mib = await asyncio.to_thread(_sample_process_memory)
        peak_gpu = max(peak_gpu, gpu_mib)
        peak_rss = max(peak_rss, rss_mib)
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code != 200:
            raise ValidationFailure("JOB_QUERY_FAILED")
        body = response.json()
        if body.get("state") in TERMINAL_STATES:
            return body, peak_gpu, peak_rss
        await asyncio.sleep(1)
    raise ValidationFailure("JOB_TIMEOUT")


async def _create_and_submit(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    width: int,
    height: int,
    duration_seconds: int,
    steps: int,
    audio: bool,
    canary: str,
) -> str:
    create = await client.post(
        "/v1/jobs",
        headers={
            **headers,
            "Idempotency-Key": secrets.token_hex(16),
        },
        json={
            "mode": "t2v",
            "prompt": canary,
            "width": width,
            "height": height,
            "duration_seconds": duration_seconds,
            "steps": steps,
            "seed": 7,
            "audio": audio,
        },
    )
    if create.status_code != 201:
        raise ValidationFailure("CREATE_FAILED")
    job_id = create.json().get("job_id")
    if not isinstance(job_id, str):
        raise ValidationFailure("CREATE_INVALID_RESPONSE")
    submit = await client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
    if submit.status_code not in {200, 202}:
        raise ValidationFailure("SUBMIT_FAILED")
    return job_id


async def _run_success_case(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    name: str,
    width: int,
    height: int,
    duration_seconds: int,
    steps: int,
    audio: bool,
    timeout_seconds: float,
    quality_frame: Path | None = None,
) -> CaseResult:
    canary = (
        "A calm ocean at sunrise, natural motion, stable camera; "
        f"private validation marker {secrets.token_hex(16)}"
    )
    started = time.monotonic()
    job_id = await _create_and_submit(
        client,
        headers,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        steps=steps,
        audio=audio,
        canary=canary,
    )
    terminal, peak_gpu, peak_rss = await _wait_terminal(
        client,
        job_id,
        headers,
        timeout_seconds=timeout_seconds,
    )
    if terminal.get("state") != "READY":
        error = terminal.get("error")
        code = error.get("code") if isinstance(error, dict) else "UNKNOWN"
        raise ValidationFailure(f"GENERATION_NOT_READY:{code}")
    result_info = terminal.get("result")
    if not isinstance(result_info, dict):
        raise ValidationFailure("RESULT_METADATA_MISSING")
    download = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
    if download.status_code != 200:
        raise ValidationFailure("RESULT_DOWNLOAD_FAILED")
    media = download.content
    digest = hashlib.sha256(media).hexdigest()
    if (
        len(media) != result_info.get("size_bytes")
        or digest != result_info.get("sha256")
        or download.headers.get("x-content-sha256") != digest
        or download.headers.get("cache-control") != "no-store"
        or download.headers.get("accept-ranges") != "none"
    ):
        raise ValidationFailure("RESULT_INTEGRITY_FAILED")
    await asyncio.to_thread(
        _probe_mp4,
        media,
        width=width,
        height=height,
        audio=audio,
    )
    if quality_frame is not None:
        await asyncio.to_thread(_extract_quality_frame, media, quality_frame)
    ack = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=headers,
        json={"size_bytes": len(media)},
    )
    if ack.status_code != 200:
        raise ValidationFailure("ACK_FAILED")
    media_size = len(media)
    media = b""
    if (await client.get(f"/v1/jobs/{job_id}", headers=headers)).status_code != 410:
        raise ValidationFailure("PURGE_NOT_VISIBLE")
    return CaseResult(
        case=name,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        steps=steps,
        audio=audio,
        elapsed_seconds=round(time.monotonic() - started, 3),
        result_bytes=media_size,
        peak_gpu_memory_mib=peak_gpu,
        peak_worker_rss_mib=peak_rss,
    )


async def _run_cancel_case(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> None:
    job_id = await _create_and_submit(
        client,
        headers,
        width=768,
        height=768,
        duration_seconds=15,
        steps=20,
        audio=False,
        canary=(
            "A small sailboat crossing a calm bay, stable camera; "
            f"private cancellation marker {secrets.token_hex(16)}"
        ),
    )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code != 200:
            raise ValidationFailure("CANCEL_QUERY_FAILED")
        state = response.json().get("state")
        if state in {"RUNNING", "ENCODING"}:
            break
        if state in TERMINAL_STATES:
            raise ValidationFailure("CANCEL_TARGET_FINISHED_EARLY")
        await asyncio.sleep(0.25)
    else:
        raise ValidationFailure("CANCEL_TARGET_TIMEOUT")
    deleted = await client.delete(f"/v1/jobs/{job_id}", headers=headers)
    if deleted.status_code != 204:
        raise ValidationFailure("CANCEL_DELETE_FAILED")
    for _ in range(240):
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code == 410:
            return
        if response.status_code == 200 and response.json().get("state") == "CANCELLED":
            return
        await asyncio.sleep(0.25)
    raise ValidationFailure("CANCEL_NOT_TERMINAL")


async def _run_result_limit_case(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> None:
    job_id = await _create_and_submit(
        client,
        headers,
        width=768,
        height=768,
        duration_seconds=5,
        steps=1,
        audio=False,
        canary=(
            "Soft geometric shapes moving slowly on a plain background; "
            f"private limit marker {secrets.token_hex(16)}"
        ),
    )
    terminal, _peak_gpu, _peak_rss = await _wait_terminal(
        client,
        job_id,
        headers,
        timeout_seconds=timeout_seconds,
    )
    error = terminal.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if terminal.get("state") != "FAILED" or code != "RESULT_TOO_LARGE":
        raise ValidationFailure("RESULT_LIMIT_NOT_ENFORCED")
    result = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
    if result.status_code == 200:
        raise ValidationFailure("PARTIAL_RESULT_EXPOSED")


def _build_app(*, max_result_bytes: int = 512 * 1024 * 1024):
    issued = issue_credential(kid="m2-validation", owner_id="internal-research")
    settings = RuntimeSettings(
        environment=Environment.TEST,
        worker_backend=WorkerBackend.COMFY,
        comfy_model_variant=ComfyModelVariant.FP8_SCALED,
        comfy_port=8188,
        request_rate_capacity=10_000,
        request_rate_refill_per_second=10_000.0,
        result_ttl_seconds=600,
        max_result_bytes=max_result_bytes,
    )
    app = create_app(
        settings=settings,
        credential_store=CredentialStore([issued.record]),
    )
    token = issued.token.get_secret_value()
    return app, {"Authorization": f"Bearer {token}"}


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    before_persistent = _persistent_inventory()
    before_ram = _ram_io_inventory()
    app, headers = _build_app()
    cases = []
    if not args.failure_only:
        cases.append(
            ("quality-square", 768, 768, 5, args.quality_steps, False)
        )
    if args.full:
        cases.extend(
            [
                ("coverage-square-audio", 768, 768, 10, 1, True),
                ("coverage-square", 768, 768, 15, 1, False),
            ]
        )
    results: list[CaseResult] = []
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m2-validation",
            timeout=None,
        ) as client:
            health = await client.get("/v1/health")
            if health.status_code != 200 or health.json().get("status") != "ok":
                raise ValidationFailure("GATEWAY_NOT_HEALTHY")
            for name, width, height, duration, steps, audio in cases:
                results.append(
                    await _run_success_case(
                        client,
                        headers,
                        name=name,
                        width=width,
                        height=height,
                        duration_seconds=duration,
                        steps=steps,
                        audio=audio,
                        timeout_seconds=args.timeout_seconds,
                        quality_frame=(
                            args.quality_frame if name == "quality-landscape" else None
                        ),
                    )
                )
            if args.full or args.failure_only:
                await _run_cancel_case(
                    client,
                    headers,
                    timeout_seconds=args.timeout_seconds,
                )
    result_limit = "NOT_RUN"
    if args.full or args.failure_only:
        limited_app, limited_headers = _build_app(max_result_bytes=1)
        async with limited_app.router.lifespan_context(limited_app):
            async with AsyncClient(
                transport=ASGITransport(
                    app=limited_app,
                    raise_app_exceptions=False,
                ),
                base_url="http://m2-validation",
                timeout=None,
            ) as limited_client:
                await _run_result_limit_case(
                    limited_client,
                    limited_headers,
                    timeout_seconds=args.timeout_seconds,
                )
                result_limit = "PASS"
    after_ram = _ram_io_inventory()
    after_persistent = _persistent_inventory()
    if before_ram != after_ram:
        raise ValidationFailure("WORKER_RAM_IO_NOT_CLEAN")
    if before_persistent != after_persistent:
        raise ValidationFailure("PERSISTENT_FILE_DIFF_DETECTED")
    return {
        "status": "PASS",
        "profile": "compatibility_fp8",
        "cases": [asdict(result) for result in results],
        "cancel": "PASS" if args.full or args.failure_only else "NOT_RUN",
        "result_limit": result_limit,
        "persistent_diff": "PASS",
        "ram_io_cleanup": "PASS",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true")
    mode.add_argument(
        "--failure-only",
        action="store_true",
        help="rerun cancellation and result-limit paths without success cases",
    )
    parser.add_argument("--quality-steps", type=int, default=20, choices=range(1, 101))
    parser.add_argument("--quality-frame", type=Path)
    parser.add_argument("--timeout-seconds", type=float, default=3600.0)
    arguments = parser.parse_args()
    try:
        summary = asyncio.run(_run(arguments))
    except ValidationFailure as exc:
        print(json.dumps({"status": "FAIL", "code": str(exc)}, sort_keys=True))
        return 1
    except Exception:
        print(json.dumps({"status": "FAIL", "code": "INTERNAL_VALIDATION_ERROR"}))
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
