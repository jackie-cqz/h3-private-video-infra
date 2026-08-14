"""Private, zero-persistence ComfyUI VIDEO nodes for the H3 Worker.

This module intentionally has no file, preview, arbitrary URL, or proxy
surface.  The only network destination is a literal loopback callback owned by
the Gateway.  User content and exception details never appear in node errors.

The nodes use ComfyUI's v0.32 ``VIDEO`` contract: ``video.get_components()``
returns images in ``[B, H, W, C]``, optional audio in ``[B, C, T]``, and a
frame rate.  Torch is deliberately not imported at module import time, which
keeps registration and boundary tests independent of a CUDA installation.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import math
import re
import struct
import warnings
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any, Final

from h3_private_runtime.ffmpeg_pipe import (
    FFmpegErrorCode,
    FFmpegPipeConfig,
    FFmpegPipeEncoder,
    FFmpegPipeError,
    RawAudioSpec,
    RawVideoSpec,
)


CALLBACK_HOST: Final[str] = "127.0.0.1"
CALLBACK_PORT: Final[int] = 9188
AUTHORIZATION_SCHEME: Final[str] = "PrivateCallback"
PROGRESS_PATH: Final[str] = "/v1/progress"
RESULT_CHUNK_PATH: Final[str] = "/v1/result"
RESULT_COMPLETE_PATH: Final[str] = "/v1/complete"
RESULT_ABORT_PATH: Final[str] = "/v1/abort"
ASSET_HOST: Final[str] = "127.0.0.1"
ASSET_PORT: Final[int] = 9189
ASSET_PATH: Final[str] = "/v1/asset"
ASSET_AUTHORIZATION_SCHEME: Final[str] = "PrivateAsset"

_CALLBACK_TIMEOUT_SECONDS: Final[float] = 10.0
_ABORT_TIMEOUT_SECONDS: Final[float] = 2.0
_MAX_RESPONSE_HEADER_BYTES: Final[int] = 8 * 1024
_MAX_RESPONSE_HEADERS: Final[int] = 64
_MAX_FRAME_COUNT: Final[int] = 3_600
_MAX_ASSET_BYTES: Final[int] = 32 * 1024 * 1024
_MAX_IMAGE_EDGE: Final[int] = 8_192
_MAX_IMAGE_PIXELS: Final[int] = 32 * 1024 * 1024
_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^h3cb1\.([A-Za-z0-9_-]{43,86})$"
)
_ASSET_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^h3at1\.([A-Za-z0-9_-]{43})$"
)


class PrivateNodeErrorCode(StrEnum):
    TOKEN_INVALID = "PRIVATE_TOKEN_INVALID"
    CALLBACK_FAILED = "PRIVATE_CALLBACK_FAILED"
    MEDIA_INVALID = "PRIVATE_MEDIA_INVALID"
    OUTPUT_FAILED = "PRIVATE_OUTPUT_FAILED"
    ASSET_TOKEN_INVALID = "PRIVATE_ASSET_TOKEN_INVALID"
    ASSET_FETCH_FAILED = "PRIVATE_ASSET_FETCH_FAILED"
    ASSET_DECODE_FAILED = "PRIVATE_ASSET_DECODE_FAILED"


class PrivateAbortCode(StrEnum):
    ENCODING_FAILED = "ENCODING_FAILED"
    GENERATION_INTERRUPTED = "GENERATION_INTERRUPTED"
    RESULT_TOO_LARGE = "RESULT_TOO_LARGE"


class PrivateNodeError(RuntimeError):
    """A stable content-free error safe for the internal lifecycle mapper."""

    __slots__ = ("code",)

    def __init__(self, code: PrivateNodeErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


def _validate_callback_token(value: object) -> str:
    if not isinstance(value, str) or len(value) > 96:
        raise PrivateNodeError(PrivateNodeErrorCode.TOKEN_INVALID)
    match = _TOKEN_PATTERN.fullmatch(value)
    if match is None:
        raise PrivateNodeError(PrivateNodeErrorCode.TOKEN_INVALID)
    encoded = match.group(1)
    try:
        padding = "=" * ((4 - len(encoded) % 4) % 4)
        decoded = base64.b64decode(
            (encoded + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise PrivateNodeError(PrivateNodeErrorCode.TOKEN_INVALID) from None
    if not 32 <= len(decoded) <= 64:
        raise PrivateNodeError(PrivateNodeErrorCode.TOKEN_INVALID)
    return value


def _validate_asset_token(value: object) -> str:
    if not isinstance(value, str) or len(value) > 96:
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_TOKEN_INVALID)
    match = _ASSET_TOKEN_PATTERN.fullmatch(value)
    if match is None:
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_TOKEN_INVALID)
    try:
        decoded = base64.b64decode(
            (match.group(1) + "=").encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_TOKEN_INVALID) from None
    if len(decoded) != 32:
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_TOKEN_INVALID)
    return value


def _wipe_mutable(buffer: bytearray | None) -> None:
    if buffer is None:
        return
    buffer[:] = b"\x00" * len(buffer)
    buffer.clear()


class LoopbackAssetClient:
    """Fetch one opaque asset from the Gateway's fixed loopback endpoint."""

    __slots__ = ("_token",)

    def __init__(self, asset_token: str) -> None:
        self._token = _validate_asset_token(asset_token)

    async def fetch(self) -> bytearray:
        writer: Any | None = None
        try:
            async with asyncio.timeout(_CALLBACK_TIMEOUT_SECONDS):
                reader, writer = await asyncio.open_connection(
                    ASSET_HOST,
                    ASSET_PORT,
                    limit=_MAX_RESPONSE_HEADER_BYTES,
                )
                request = (
                    f"GET {ASSET_PATH} HTTP/1.1\r\n"
                    f"Host: {ASSET_HOST}:{ASSET_PORT}\r\n"
                    f"Authorization: {ASSET_AUTHORIZATION_SCHEME} {self._token}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(request)
                await writer.drain()
                status, headers = await self._read_headers(reader)
                if status != 200:
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                if headers.get("content-type") != "application/octet-stream":
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                raw_length = headers.get("content-length", "")
                raw_digest = headers.get("x-content-sha256", "")
                if not raw_length.isdigit() or not re.fullmatch(
                    r"[0-9a-f]{64}", raw_digest
                ):
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                length = int(raw_length)
                if not 1 <= length <= _MAX_ASSET_BYTES:
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                received = await reader.readexactly(length)
                if await reader.read(1):
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                buffer = bytearray(received)
                if not hashlib.sha256(buffer).hexdigest() == raw_digest:
                    _wipe_mutable(buffer)
                    raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
                return buffer
        except asyncio.CancelledError:
            raise
        except PrivateNodeError:
            raise
        except Exception:
            raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED) from None
        finally:
            if writer is not None:
                try:
                    writer.close()
                    async with asyncio.timeout(1.0):
                        await writer.wait_closed()
                except (Exception, asyncio.CancelledError):
                    pass

    @staticmethod
    async def _read_headers(
        reader: Any,
    ) -> tuple[int, dict[str, str]]:
        status_line = await reader.readline()
        if not isinstance(status_line, bytes) or not status_line.endswith(b"\r\n"):
            raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
        parts = status_line[:-2].split(b" ", 2)
        if (
            len(parts) < 2
            or parts[0] not in {b"HTTP/1.0", b"HTTP/1.1"}
            or len(parts[1]) != 3
            or not parts[1].isdigit()
        ):
            raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
        total = len(status_line)
        headers: dict[str, str] = {}
        for _ in range(_MAX_RESPONSE_HEADERS):
            line = await reader.readline()
            total += len(line)
            if total > _MAX_RESPONSE_HEADER_BYTES:
                raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
            if line == b"\r\n":
                return int(parts[1]), headers
            if not line.endswith(b"\r\n") or b":" not in line:
                raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
            name, value = line[:-2].split(b":", 1)
            try:
                key = name.decode("ascii").lower()
                decoded = value.decode("ascii").strip()
            except UnicodeError:
                raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED) from None
            if key in headers:
                raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)
            headers[key] = decoded
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_FETCH_FAILED)


def _decode_private_image(buffer: bytearray) -> object:
    """Decode a bounded still image without exposing a filename or metadata."""

    try:
        import numpy
        import torch
        from PIL import Image, ImageOps

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with io.BytesIO(buffer) as source:
                with Image.open(source) as image:
                    if image.format not in {"PNG", "JPEG", "WEBP"}:
                        raise ValueError
                    if int(getattr(image, "n_frames", 1)) != 1:
                        raise ValueError
                    width, height = image.size
                    if (
                        not 1 <= width <= _MAX_IMAGE_EDGE
                        or not 1 <= height <= _MAX_IMAGE_EDGE
                        or width * height > _MAX_IMAGE_PIXELS
                    ):
                        raise ValueError
                    transposed = ImageOps.exif_transpose(image)
                    converted = transposed.convert("RGB")
                    converted.load()
                    array = numpy.asarray(converted, dtype=numpy.float32) / 255.0
                    tensor = torch.from_numpy(array.copy()).unsqueeze(0)
                    return tensor
    except Exception:
        raise PrivateNodeError(PrivateNodeErrorCode.ASSET_DECODE_FAILED) from None


class LoopbackCallbackClient:
    """Minimal HTTP/1.1 client with one compile-time destination.

    Direct ``asyncio.open_connection`` calls bypass environment proxy settings.
    The constructor deliberately accepts only a capability token: neither a
    URL nor a host/port can enter through the workflow.
    """

    __slots__ = ("_next_sequence", "_token")

    def __init__(self, callback_token: str) -> None:
        self._token = _validate_callback_token(callback_token)
        self._next_sequence = 0

    @classmethod
    def for_output(cls, callback_token: str) -> LoopbackCallbackClient:
        """Start after the fixed bridge's one successful progress event."""

        client = cls(callback_token)
        client._next_sequence = 1
        return client

    async def progress_encoding(self) -> None:
        sequence = self._next_sequence
        body = (
            f'{{"sequence":{sequence},"stage":"encoding","percent":80}}'.encode(
                "ascii"
            )
        )
        await self._post(
            PROGRESS_PATH,
            body,
            content_type="application/json",
        )
        self._next_sequence = sequence + 1

    async def push_chunk(self, chunk: bytes) -> None:
        if type(chunk) is not bytes or not chunk:
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
        sequence = self._next_sequence
        await self._post(
            RESULT_CHUNK_PATH,
            chunk,
            content_type="application/octet-stream",
            sequence=sequence,
        )
        self._next_sequence = sequence + 1

    async def complete(self) -> None:
        sequence = self._next_sequence
        await self._post(
            RESULT_COMPLETE_PATH,
            f'{{"sequence":{sequence}}}'.encode("ascii"),
            content_type="application/json",
        )
        self._next_sequence = sequence + 1

    async def abort(self, error_code: PrivateAbortCode) -> None:
        if not isinstance(error_code, PrivateAbortCode):
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
        sequence = self._next_sequence
        await self._post(
            RESULT_ABORT_PATH,
            (
                f'{{"sequence":{sequence},"error_code":"{error_code.value}"}}'
            ).encode("ascii"),
            content_type="application/json",
        )
        self._next_sequence = sequence + 1

    async def _post(
        self,
        path: str,
        body: bytes,
        *,
        content_type: str,
        sequence: int | None = None,
    ) -> None:
        writer: Any | None = None
        try:
            async with asyncio.timeout(_CALLBACK_TIMEOUT_SECONDS):
                reader, writer = await asyncio.open_connection(
                    CALLBACK_HOST,
                    CALLBACK_PORT,
                    limit=_MAX_RESPONSE_HEADER_BYTES,
                )
                headers = [
                    f"POST {path} HTTP/1.1",
                    f"Host: {CALLBACK_HOST}:{CALLBACK_PORT}",
                    f"Authorization: {AUTHORIZATION_SCHEME} {self._token}",
                    f"Content-Type: {content_type}",
                    f"Content-Length: {len(body)}",
                    "Connection: close",
                ]
                if sequence is not None:
                    headers.append(f"X-H3-Sequence: {sequence}")
                request = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
                writer.write(request)
                writer.write(body)
                await writer.drain()
                await self._require_success_response(reader)
        except asyncio.CancelledError:
            raise
        except PrivateNodeError:
            raise
        except Exception:
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED) from None
        finally:
            if writer is not None:
                try:
                    writer.close()
                    async with asyncio.timeout(1.0):
                        await writer.wait_closed()
                except (Exception, asyncio.CancelledError):
                    pass

    @staticmethod
    async def _require_success_response(reader: Any) -> None:
        status_line = await reader.readline()
        if (
            not isinstance(status_line, bytes)
            or not status_line.endswith(b"\r\n")
            or len(status_line) > 128
        ):
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
        parts = status_line[:-2].split(b" ", 2)
        if (
            len(parts) < 2
            or parts[0] not in {b"HTTP/1.0", b"HTTP/1.1"}
            or len(parts[1]) != 3
            or not parts[1].isdigit()
        ):
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
        status = int(parts[1])

        total = len(status_line)
        terminated = False
        for _ in range(_MAX_RESPONSE_HEADERS):
            line = await reader.readline()
            if not isinstance(line, bytes):
                raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
            total += len(line)
            if total > _MAX_RESPONSE_HEADER_BYTES:
                raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
            if line == b"\r\n":
                terminated = True
                break
            if not line.endswith(b"\r\n") or b":" not in line:
                raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)
        if not terminated or not 200 <= status < 300:
            raise PrivateNodeError(PrivateNodeErrorCode.CALLBACK_FAILED)


def _shape(value: object, dimensions: int) -> tuple[int, ...]:
    raw_shape = getattr(value, "shape", None)
    if raw_shape is None:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        items = tuple(raw_shape)
    except (TypeError, ValueError):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
    if len(items) != dimensions:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    result: list[int] = []
    for item in items:
        if isinstance(item, bool):
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
        try:
            converted = int(item)
        except (TypeError, ValueError, OverflowError):
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
        if converted != item or converted < 0:
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
        result.append(converted)
    return tuple(result)


def _tensor_is_finite(value: Any) -> bool:
    try:
        return bool(value.isfinite().all().item())
    except Exception:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None


def _has_fast_tensor_ops(value: object, methods: Iterable[str]) -> bool:
    return all(callable(getattr(value, method, None)) for method in methods)


def _frame_to_rgb24(frame: object, *, width: int, height: int) -> bytes:
    if _shape(frame, 3) != (height, width, 3):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)

    if _has_fast_tensor_ops(
        frame,
        ("detach", "to", "is_floating_point", "isfinite"),
    ):
        try:
            tensor = frame.detach().to(device="cpu")  # type: ignore[attr-defined]
            if not bool(tensor.is_floating_point()) or not _tensor_is_finite(tensor):
                raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
            encoded = (
                tensor.clamp(0.0, 1.0)
                .mul(255.0)
                .round()
                .byte()
                .contiguous()
                .numpy()
                .tobytes(order="C")
            )
        except PrivateNodeError:
            raise
        except Exception:
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
        if type(encoded) is not bytes or len(encoded) != width * height * 3:
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
        return encoded

    tolist = getattr(frame, "tolist", None)
    if not callable(tolist):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        rows = tolist()
        output = bytearray()
        if not isinstance(rows, list) or len(rows) != height:
            raise ValueError
        for row in rows:
            if not isinstance(row, list) or len(row) != width:
                raise ValueError
            for pixel in row:
                if not isinstance(pixel, list) or len(pixel) != 3:
                    raise ValueError
                for channel in pixel:
                    if isinstance(channel, bool):
                        raise ValueError
                    numeric = float(channel)
                    if not math.isfinite(numeric):
                        raise ValueError
                    output.append(round(min(1.0, max(0.0, numeric)) * 255.0))
    except (TypeError, ValueError, OverflowError):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
    return bytes(output)


def _video_source(images: object) -> tuple[RawVideoSpec, Iterable[bytes]]:
    frame_count, height, width, channels = _shape(images, 4)
    if channels != 3 or not 1 <= frame_count <= _MAX_FRAME_COUNT:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        spec = RawVideoSpec(
            width=width,
            height=height,
            frame_count=frame_count,
        )
    except (TypeError, ValueError):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None

    def frames() -> Iterable[bytes]:
        for index in range(frame_count):
            try:
                frame = images[index]  # type: ignore[index]
            except Exception:
                raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
            yield _frame_to_rgb24(frame, width=width, height=height)

    return spec, frames()


def _sample_to_s16(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError
    return round(min(1.0, max(-1.0, numeric)) * 32767.0)


def _audio_to_pcm(audio: object) -> tuple[RawAudioSpec, tuple[bytes, ...]]:
    if not isinstance(audio, Mapping) or set(audio) != {"waveform", "sample_rate"}:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    sample_rate = audio.get("sample_rate")
    if isinstance(sample_rate, bool) or sample_rate != 32_000:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    waveform = audio.get("waveform")
    batch, channels, sample_count = _shape(waveform, 3)
    if batch != 1 or channels not in {1, 2} or sample_count <= 0:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        spec = RawAudioSpec(sample_count=sample_count)
    except (TypeError, ValueError):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None

    if _has_fast_tensor_ops(
        waveform,
        ("detach", "to", "is_floating_point", "isfinite"),
    ):
        try:
            tensor = waveform.detach().to(device="cpu")  # type: ignore[attr-defined]
            if not bool(tensor.is_floating_point()) or not _tensor_is_finite(tensor):
                raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
            tensor = tensor[0]
            if channels == 1:
                tensor = tensor.repeat(2, 1)
            encoded = (
                tensor.clamp(-1.0, 1.0)
                .mul(32767.0)
                .round()
                .short()
                .transpose(0, 1)
                .contiguous()
                .numpy()
                .tobytes(order="C")
            )
        except PrivateNodeError:
            raise
        except Exception:
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
        if type(encoded) is not bytes or len(encoded) != spec.expected_bytes:
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
        return spec, (encoded,)

    tolist = getattr(waveform, "tolist", None)
    if not callable(tolist):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        batches = tolist()
        if not isinstance(batches, list) or len(batches) != 1:
            raise ValueError
        source_channels = batches[0]
        if not isinstance(source_channels, list) or len(source_channels) != channels:
            raise ValueError
        if any(
            not isinstance(channel, list) or len(channel) != sample_count
            for channel in source_channels
        ):
            raise ValueError
        if channels == 1:
            source_channels = [source_channels[0], source_channels[0]]
        output = bytearray()
        for index in range(sample_count):
            for channel in source_channels:
                output.extend(struct.pack("<h", _sample_to_s16(channel[index])))
    except (TypeError, ValueError, OverflowError, struct.error):
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
    return spec, (bytes(output),)


def _extract_components(
    video: object,
    *,
    audio_enabled: bool,
) -> tuple[RawVideoSpec, Iterable[bytes], RawAudioSpec | None, Iterable[bytes] | None]:
    get_components = getattr(video, "get_components", None)
    if not callable(get_components) or type(audio_enabled) is not bool:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    try:
        components = get_components()
        images = components.images
        audio = components.audio
        frame_rate = components.frame_rate
    except Exception:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID) from None
    if isinstance(frame_rate, bool) or frame_rate != 24:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    video_spec, video_source = _video_source(images)
    if not audio_enabled:
        return video_spec, video_source, None, None
    if audio is None:
        raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
    audio_spec, audio_source = _audio_to_pcm(audio)
    return video_spec, video_source, audio_spec, audio_source


async def _best_effort_abort(
    client: LoopbackCallbackClient,
    error_code: PrivateAbortCode,
) -> None:
    try:
        async with asyncio.timeout(_ABORT_TIMEOUT_SECONDS):
            await client.abort(error_code)
    except (Exception, asyncio.CancelledError):
        pass


class PrivateMemoryAssetLoad:
    """Consume and decode one Gateway-owned still image entirely in memory."""

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, dict[str, tuple[object, ...]]]:
        return {
            "required": {
                "asset_token": ("STRING", {"default": "", "multiline": False}),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "load"
    CATEGORY = "H3 Private"

    async def load(self, asset_token: str) -> tuple[object]:
        buffer: bytearray | None = None
        try:
            buffer = await LoopbackAssetClient(asset_token).fetch()
            # Decoding runs inside the dedicated single-job Worker process;
            # keeping it synchronous avoids leaving a background thread with
            # an additional image-byte lifetime during cancellation.
            image = _decode_private_image(buffer)
            return (image,)
        finally:
            _wipe_mutable(buffer)


class PrivateProgressBridge:
    """Signal the fixed encoding transition and pass the VIDEO through."""

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, dict[str, tuple[object, ...]]]:
        return {
            "required": {
                "video": ("VIDEO",),
                "callback_token": ("STRING", {"default": "", "multiline": False}),
            }
        }

    RETURN_TYPES = ("VIDEO",)
    RETURN_NAMES = ("video",)
    FUNCTION = "bridge"
    CATEGORY = "H3 Private"

    async def bridge(self, video: object, callback_token: str) -> tuple[object]:
        if not callable(getattr(video, "get_components", None)):
            raise PrivateNodeError(PrivateNodeErrorCode.MEDIA_INVALID)
        client = LoopbackCallbackClient(callback_token)
        await client.progress_encoding()
        return (video,)


class PrivateVideoStreamOutput:
    """Encode a VIDEO through anonymous pipes and stream it to the Gateway."""

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, dict[str, tuple[object, ...]]]:
        return {
            "required": {
                "video": ("VIDEO",),
                "callback_token": ("STRING", {"default": "", "multiline": False}),
                "audio_enabled": ("BOOLEAN", {"default": True}),
            }
        }

    RETURN_TYPES: tuple[()] = ()
    FUNCTION = "stream"
    OUTPUT_NODE = True
    CATEGORY = "H3 Private"

    async def stream(
        self,
        video: object,
        callback_token: str,
        audio_enabled: bool,
    ) -> tuple[()]:
        client = LoopbackCallbackClient.for_output(callback_token)
        try:
            video_spec, video_source, audio_spec, audio_source = _extract_components(
                video,
                audio_enabled=audio_enabled,
            )
            encoder = FFmpegPipeEncoder(
                FFmpegPipeConfig(video=video_spec, audio=audio_spec)
            )
            await encoder.encode(
                video_source,
                client.push_chunk,
                audio_source=audio_source,
            )
            await client.complete()
        except asyncio.CancelledError:
            await _best_effort_abort(
                client,
                PrivateAbortCode.GENERATION_INTERRUPTED,
            )
            raise
        except Exception as exc:
            error_code = (
                PrivateAbortCode.RESULT_TOO_LARGE
                if isinstance(exc, FFmpegPipeError)
                and exc.code is FFmpegErrorCode.OUTPUT_TOO_LARGE
                else PrivateAbortCode.ENCODING_FAILED
            )
            await _best_effort_abort(client, error_code)
            raise PrivateNodeError(PrivateNodeErrorCode.OUTPUT_FAILED) from None
        return ()


__all__ = [
    "ASSET_AUTHORIZATION_SCHEME",
    "ASSET_HOST",
    "ASSET_PATH",
    "ASSET_PORT",
    "AUTHORIZATION_SCHEME",
    "CALLBACK_HOST",
    "CALLBACK_PORT",
    "LoopbackAssetClient",
    "LoopbackCallbackClient",
    "PrivateMemoryAssetLoad",
    "PrivateNodeError",
    "PrivateNodeErrorCode",
    "PrivateAbortCode",
    "PrivateProgressBridge",
    "PrivateVideoStreamOutput",
    "PROGRESS_PATH",
    "RESULT_ABORT_PATH",
    "RESULT_CHUNK_PATH",
    "RESULT_COMPLETE_PATH",
]
