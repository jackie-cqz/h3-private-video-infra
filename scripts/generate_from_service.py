#!/usr/bin/env python3
"""Generate one T2V MP4 through an already-running private Gateway.

The bearer token is read from a mode-0600 RAM-backed file so it never appears
in process arguments.  With no positional prompt the client asks for it on
stdin, keeping it out of shell history.  The verified MP4 is stored under a
private local output directory before the server result is acknowledged.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import ssl
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from httpx import AsyncClient, HTTPError


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TOKEN_FILE = Path("/dev/shm/h3-private-client-token")
DEFAULT_OUTPUT_DIRECTORY = ROOT / "h3_outputs"
TERMINAL_STATES = frozenset({"READY", "FAILED", "CANCELLED"})


class ClientFailure(RuntimeError):
    """Stable client failure that contains no Prompt, token, job id or path."""


def _load_token(path: Path) -> str:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_size > 256
        ):
            raise ClientFailure("CLIENT_TOKEN_FILE_INVALID")
        token = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        raise ClientFailure("CLIENT_TOKEN_FILE_INVALID") from None
    if not token.startswith("h3p.") or token.count(".") != 2:
        raise ClientFailure("CLIENT_TOKEN_FILE_INVALID")
    return token


def _validate_prompt(value: str) -> str:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ClientFailure("PROMPT_INVALID") from None
    if not encoded or len(encoded) > 32 * 1024 or "\x00" in value:
        raise ClientFailure("PROMPT_INVALID")
    return value


def _validate_base_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        raise ClientFailure("BASE_URL_INVALID") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ClientFailure("BASE_URL_INVALID")
    return value.rstrip("/")


def _tls_context(ca_file: Path | None) -> ssl.SSLContext:
    try:
        return ssl.create_default_context(
            cafile=os.fspath(ca_file) if ca_file is not None else None
        )
    except (OSError, ssl.SSLError):
        raise ClientFailure("CA_FILE_INVALID") from None


def _create_output_path(directory: Path) -> Path:
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        info = directory.lstat()
    except OSError:
        raise ClientFailure("OUTPUT_DIRECTORY_INVALID") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise ClientFailure("OUTPUT_DIRECTORY_INVALID")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return directory / f"h3-{stamp}-{secrets.token_hex(4)}.mp4"


def _store_verified_media(path: Path, media: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    descriptor = -1
    try:
        descriptor = os.open(path, flags, 0o600)
        view = memoryview(media)
        try:
            written = 0
            while written < len(view):
                count = os.write(descriptor, view[written:])
                if count <= 0:
                    raise OSError
                written += count
        finally:
            view.release()
        os.fdatasync(descriptor)
        os.close(descriptor)
        descriptor = -1
        parent_descriptor = os.open(
            path.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    except OSError:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            path.unlink()
        except OSError:
            pass
        raise ClientFailure("OUTPUT_WRITE_FAILED") from None


def _probe(path: Path, *, width: int, height: int) -> None:
    try:
        completed = subprocess.run(
            (
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name,codec_type,width,height,r_frame_rate",
                "-of",
                "json",
                os.fspath(path),
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=120,
            text=True,
        )
        document = json.loads(completed.stdout)
        streams = document["streams"]
        videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        raise ClientFailure("OUTPUT_PROBE_FAILED") from None
    if (
        completed.returncode != 0
        or len(videos) != 1
        or videos[0].get("codec_name") != "h264"
        or videos[0].get("width") != width
        or videos[0].get("height") != height
        or videos[0].get("r_frame_rate") != "24/1"
    ):
        raise ClientFailure("OUTPUT_PROBE_FAILED")


async def _wait_ready(
    client: AsyncClient,
    headers: dict[str, str],
    job_id: str,
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = await client.get(f"/v1/jobs/{job_id}", headers=headers)
        if response.status_code != 200:
            raise ClientFailure("JOB_QUERY_FAILED")
        body = response.json()
        state = body.get("state")
        if state in TERMINAL_STATES:
            if state != "READY":
                raise ClientFailure("GENERATION_FAILED")
            return body
        await asyncio.sleep(1.0)
    raise ClientFailure("GENERATION_TIMEOUT")


async def _generate(args: argparse.Namespace, prompt: str) -> dict[str, Any]:
    if (args.width, args.height) != (768, 768):
        raise ClientFailure("RESOLUTION_INVALID")
    token = _load_token(args.token_file)
    headers = {"Authorization": f"Bearer {token}"}
    output = _create_output_path(args.output_directory)
    started = time.monotonic()
    try:
        async with AsyncClient(
            base_url=_validate_base_url(args.base_url),
            timeout=None,
            verify=_tls_context(args.ca_file),
        ) as client:
            capabilities = await client.get("/v1/capabilities", headers=headers)
            capability_body = capabilities.json()
            if (
                capabilities.status_code != 200
                or capability_body.get("resolutions")
                != [{"width": 768, "height": 768}]
            ):
                raise ClientFailure("CAPABILITIES_MISMATCH")
            created = await client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": secrets.token_hex(16)},
                json={
                    "mode": "t2v",
                    "prompt": prompt,
                    "width": args.width,
                    "height": args.height,
                    "duration_seconds": args.duration,
                    "steps": args.steps,
                    "seed": args.seed,
                    "audio": False,
                },
            )
            body = created.json()
            job_id = body.get("job_id")
            if created.status_code != 201 or not isinstance(job_id, str):
                raise ClientFailure("JOB_CREATE_FAILED")
            submitted = await client.post(
                f"/v1/jobs/{job_id}/submit",
                headers={**headers, "Content-Length": "0"},
                content=b"",
            )
            if submitted.status_code not in {200, 202}:
                raise ClientFailure("JOB_SUBMIT_FAILED")
            ready = await _wait_ready(
                client,
                headers,
                job_id,
                timeout_seconds=args.timeout_seconds,
            )
            response = await client.get(f"/v1/jobs/{job_id}/result", headers=headers)
            media = response.content
            result = ready.get("result")
            digest = hashlib.sha256(media).hexdigest()
            if (
                response.status_code != 200
                or not isinstance(result, dict)
                or len(media) != result.get("size_bytes")
                or digest != result.get("sha256")
            ):
                raise ClientFailure("RESULT_INTEGRITY_FAILED")
            await asyncio.to_thread(_store_verified_media, output, media)
            await asyncio.to_thread(_probe, output, width=args.width, height=args.height)
            acknowledged = await client.post(
                f"/v1/jobs/{job_id}/ack",
                headers=headers,
                json={"size_bytes": len(media)},
            )
            acknowledged_body = acknowledged.json()
            if (
                acknowledged.status_code != 200
                or acknowledged_body.get("job_id") != job_id
                or acknowledged_body.get("state") != "PURGED"
            ):
                raise ClientFailure("ACK_FAILED")
            result_bytes = len(media)
            media = b""
    except HTTPError:
        raise ClientFailure("SERVICE_UNAVAILABLE") from None
    return {
        "status": "PASS",
        "output": os.fspath(output.relative_to(ROOT)),
        "size_bytes": result_bytes,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--base-url", default="https://127.0.0.1:8000")
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--output-directory", type=Path, default=DEFAULT_OUTPUT_DIRECTORY)
    parser.add_argument("--width", type=int, choices=(768,), default=768)
    parser.add_argument("--height", type=int, choices=(768,), default=768)
    parser.add_argument("--duration", type=int, choices=(5, 10, 15), default=5)
    parser.add_argument("--steps", type=int, choices=range(1, 101), default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout-seconds", type=float, default=7200.0)
    args = parser.parse_args()
    prompt = args.prompt if args.prompt is not None else input("Prompt: ")
    try:
        result = asyncio.run(_generate(args, _validate_prompt(prompt)))
    except (ClientFailure, KeyboardInterrupt) as exc:
        code = str(exc) if isinstance(exc, ClientFailure) else "CLIENT_INTERRUPTED"
        print(json.dumps({"status": "FAIL", "code": code}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
