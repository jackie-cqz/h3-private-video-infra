#!/usr/bin/env python3
"""Generate one short H3 T2V/I2V demo and persist only the final MP4.

When ``--image`` is supplied the image is uploaded as raw bytes to the
Gateway's in-memory asset slot.  It is never copied to ComfyUI's upload or
input directories; the fixed I2V graph consumes it through the one-use
loopback capability implemented by M3.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
import subprocess
import sys
import time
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


TERMINAL_STATES = frozenset({"READY", "FAILED", "CANCELLED"})


class DemoFailure(RuntimeError):
    """A stable, content-free demo failure."""


def _load_reference_image(path: Path) -> bytes:
    try:
        resolved = path.resolve(strict=True)
        stat = resolved.stat()
        if not resolved.is_file() or stat.st_size <= 0 or stat.st_size > 32 * 1024 * 1024:
            raise DemoFailure("REFERENCE_IMAGE_INVALID")
        return resolved.read_bytes()
    except DemoFailure:
        raise
    except OSError:
        raise DemoFailure("REFERENCE_IMAGE_INVALID") from None


def _validate_output(path: Path) -> Path:
    destination = path.resolve(strict=False)
    if destination.parent != ROOT or destination.suffix.lower() != ".mp4":
        raise DemoFailure("OUTPUT_PATH_INVALID")
    if destination.exists() or destination.is_symlink():
        raise DemoFailure("OUTPUT_ALREADY_EXISTS")
    return destination


async def _wait_ready(
    client: AsyncClient,
    job_id: str,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code != 200:
            raise DemoFailure("JOB_QUERY_FAILED")
        body = response.json()
        if body.get("state") in TERMINAL_STATES:
            if body.get("state") != "READY":
                raise DemoFailure("GENERATION_FAILED")
            return body
        await asyncio.sleep(1)
    raise DemoFailure("GENERATION_TIMEOUT")


def _remove_owned_final(destination: Path, identity: tuple[int, int]) -> None:
    """Best-effort unlink only when the name still denotes our own inode."""

    try:
        current = os.stat(destination, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == identity:
            destination.unlink()
    except OSError:
        pass


def _trim_to_final(
    media: bytes,
    destination: Path,
    seconds: float,
) -> tuple[int, int]:
    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(8)}.part")
    identity: tuple[int, int] | None = None
    linked = False
    command = (
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-i",
        "pipe:0",
        "-t",
        f"{seconds:.3f}",
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "24",
        "-metadata",
        "title=",
        "-metadata",
        "comment=",
        "-metadata",
        "description=",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        os.fspath(temporary),
    )
    try:
        completed = subprocess.run(
            command,
            input=media,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=300,
        )
        if completed.returncode != 0 or not temporary.is_file():
            raise DemoFailure("FINAL_TRIM_FAILED")
        temporary.chmod(0o600)
        item = temporary.stat(follow_symlinks=False)
        identity = (item.st_dev, item.st_ino)
        os.link(temporary, destination, follow_symlinks=False)
        linked = True
        temporary.unlink()
        return identity
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if linked and identity is not None:
            _remove_owned_final(destination, identity)
        raise


def _store_native_final(media: bytes, destination: Path) -> tuple[int, int]:
    """Atomically persist the verified native MP4 without re-encoding it."""

    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(8)}.part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = -1
    linked = False
    identity: tuple[int, int] | None = None
    try:
        fd = os.open(temporary, flags, 0o600)
        view = memoryview(media)
        offset = 0
        try:
            while offset < len(view):
                written = os.write(fd, view[offset:])
                if written <= 0:
                    raise DemoFailure("FINAL_WRITE_FAILED")
                offset += written
        finally:
            view.release()
        os.fdatasync(fd)
        item = os.fstat(fd)
        identity = (item.st_dev, item.st_ino)
        os.close(fd)
        fd = -1
        os.link(temporary, destination, follow_symlinks=False)
        linked = True
        temporary.unlink()
        directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return identity
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if linked and identity is not None:
            _remove_owned_final(destination, identity)
        raise


def _probe_final(path: Path, *, expected_seconds: float) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            (
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration,size:stream=codec_name,width,height,r_frame_rate",
                "-of",
                "json",
                os.fspath(path),
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=60,
            text=True,
        )
        import json

        document = json.loads(completed.stdout)
        duration = float(document["format"]["duration"])
        stream = document["streams"][0]
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        raise DemoFailure("FINAL_PROBE_FAILED") from None
    if (
        completed.returncode != 0
        or stream.get("codec_name") != "h264"
        or stream.get("r_frame_rate") != "24/1"
        or not expected_seconds - 0.1 <= duration <= expected_seconds + 0.1
    ):
        raise DemoFailure("FINAL_PROBE_FAILED")
    return {
        "duration_seconds": round(duration, 3),
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "size_bytes": path.stat().st_size,
    }


async def _generate(args: argparse.Namespace) -> dict[str, Any]:
    destination = _validate_output(args.output)
    # Read before starting the in-process Gateway.  The bounded client-side
    # file read is synchronous to avoid Python 3.13's short-lived default
    # executor shutdown race.
    reference_image = _load_reference_image(args.image) if args.image is not None else None
    issued = issue_credential(kid="demo", owner_id="internal-research")
    settings = RuntimeSettings(
        environment=Environment.TEST,
        worker_backend=WorkerBackend.COMFY,
        comfy_model_variant=ComfyModelVariant.FP8_SCALED,
        comfy_port=8188,
        request_rate_capacity=10_000,
        request_rate_refill_per_second=10_000.0,
        result_ttl_seconds=600,
    )
    app = create_app(
        settings=settings,
        credential_store=CredentialStore([issued.record]),
    )
    headers = {"Authorization": f"Bearer {issued.token.get_secret_value()}"}
    started = time.monotonic()
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://h3-demo",
            timeout=None,
        ) as client:
            created = await client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": secrets.token_hex(16)},
                json={
                    "mode": "i2v" if reference_image is not None else "t2v",
                    "prompt": args.prompt,
                    "width": 768,
                    "height": 768,
                    "duration_seconds": 5,
                    "steps": args.steps,
                    "seed": args.seed,
                    "audio": False,
                },
            )
            if created.status_code != 201:
                raise DemoFailure("CREATE_FAILED")
            job_id = created.json().get("job_id")
            if not isinstance(job_id, str):
                raise DemoFailure("CREATE_FAILED")
            if reference_image is not None:
                assets = created.json().get("assets")
                if not isinstance(assets, list) or len(assets) != 1:
                    raise DemoFailure("ASSET_SLOT_MISSING")
                asset = assets[0]
                asset_id = asset.get("asset_id") if isinstance(asset, dict) else None
                if not isinstance(asset_id, str) or asset.get("role") != "input_image":
                    raise DemoFailure("ASSET_SLOT_MISSING")
                uploaded = await client.put(
                    f"/v1/jobs/{job_id}/assets/{asset_id}",
                    headers={
                        **headers,
                        "Content-Type": "application/octet-stream",
                        "X-Content-SHA256": hashlib.sha256(reference_image).hexdigest(),
                    },
                    content=reference_image,
                )
                if uploaded.status_code != 200:
                    raise DemoFailure("ASSET_UPLOAD_FAILED")
                reference_image = None
            submitted = await client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
            if submitted.status_code not in {200, 202}:
                raise DemoFailure("SUBMIT_FAILED")
            ready = await _wait_ready(
                client,
                job_id,
                headers,
                timeout_seconds=args.timeout_seconds,
            )
            downloaded = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
            if downloaded.status_code != 200:
                raise DemoFailure("DOWNLOAD_FAILED")
            media = downloaded.content
            result = ready.get("result")
            digest = hashlib.sha256(media).hexdigest()
            if (
                not isinstance(result, dict)
                or len(media) != result.get("size_bytes")
                or digest != result.get("sha256")
            ):
                raise DemoFailure("RESULT_INTEGRITY_FAILED")
            output_error: BaseException | None = None
            published_identity: tuple[int, int] | None = None
            probe: dict[str, Any] | None = None
            try:
                if args.native:
                    published_identity = await asyncio.to_thread(
                        _store_native_final,
                        media,
                        destination,
                    )
                    expected_seconds = 124 / 24
                else:
                    published_identity = await asyncio.to_thread(
                        _trim_to_final,
                        media,
                        destination,
                        args.seconds,
                    )
                    expected_seconds = args.seconds
                probe = await asyncio.to_thread(
                    _probe_final,
                    destination,
                    expected_seconds=expected_seconds,
                )
            except BaseException as exc:
                output_error = exc
            try:
                acknowledged = await client.post(
                    f"/v1/jobs/{job_id}/ack",
                    headers=headers,
                    json={"size_bytes": len(media)},
                )
            except BaseException:
                if published_identity is not None:
                    _remove_owned_final(destination, published_identity)
                raise DemoFailure("ACK_FAILED")
            if acknowledged.status_code != 200:
                if published_identity is not None:
                    _remove_owned_final(destination, published_identity)
                raise DemoFailure("ACK_FAILED")
            media = b""
            if output_error is not None:
                if published_identity is not None:
                    _remove_owned_final(destination, published_identity)
                raise output_error
            assert probe is not None
    return {
        "status": "PASS",
        "output": destination.name,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        **probe,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "h3_demo_4s.mp4")
    parser.add_argument("--seconds", type=float, default=4.0, choices=(3.0, 4.0))
    parser.add_argument(
        "--native",
        action="store_true",
        help="save the native 124-frame result without trimming or re-encoding",
    )
    parser.add_argument("--steps", type=int, default=4, choices=range(1, 21))
    parser.add_argument("--seed", type=int, default=20260813)
    parser.add_argument(
        "--image",
        type=Path,
        help="optional PNG/JPEG/WebP first-frame image; enables the M3 I2V path",
    )
    parser.add_argument(
        "--prompt",
        default=(
            "A single orange tabby cat sits on a weathered wooden windowsill in warm "
            "morning light. Locked-off medium close-up, with the camera completely "
            "still. The cat remains in the same position, slowly turns its head from "
            "left to right, blinks once, and gently swishes only the tip of its tail. "
            "Fine individual fur, crisp whiskers, clear green eyes, and consistent "
            "facial markings are visible throughout. A linen curtain moves slightly "
            "in a soft breeze and a few dust motes drift through the sunbeams. Natural "
            "colors, shallow depth of field, photorealistic cinematic detail, realistic "
            "motion, stable anatomy, one continuous uninterrupted shot."
        ),
    )
    parser.add_argument("--timeout-seconds", type=float, default=3600.0)
    args = parser.parse_args()
    try:
        result = asyncio.run(_generate(args))
    except DemoFailure as exc:
        print(f'{{"status":"FAIL","code":"{exc}"}}')
        return 1
    except Exception:
        print('{"status":"FAIL","code":"INTERNAL_DEMO_ERROR"}')
        return 1
    import json

    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
