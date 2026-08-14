"""Fail-closed CPU FFmpeg encoder using anonymous pipes only.

The encoder accepts raw RGB24 video and optional signed 16-bit PCM audio from
in-memory iterables.  FFmpeg receives both streams through pipes and emits a
fragmented MP4 through stdout.  It never creates a media or temporary file.

An output sink can observe a partial MP4 before FFmpeg reports a late failure.
Consequently, callers **must discard or abort the complete result** whenever
``encode`` raises.  The exception itself only carries a stable error code;
FFmpeg stderr, command lines, paths, and source content are not exposed.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol, TypeAlias


_VIDEO_FPS: Final = 24
_AUDIO_RATE: Final = 32_000
_AUDIO_CHANNELS: Final = 2
_BYTES_PER_AUDIO_SAMPLE: Final = 2
_READ_SIZE: Final = 64 * 1024

ByteChunk: TypeAlias = bytes | bytearray | memoryview
ByteSource: TypeAlias = Iterable[ByteChunk] | AsyncIterable[ByteChunk]


class OutputSink(Protocol):
    def __call__(self, chunk: bytes) -> Awaitable[None] | None: ...


class FFmpegErrorCode(StrEnum):
    UNAVAILABLE = "FFMPEG_UNAVAILABLE"
    TIMEOUT = "FFMPEG_TIMEOUT"
    INPUT_INVALID = "FFMPEG_INPUT_INVALID"
    PROCESS_FAILED = "FFMPEG_PROCESS_FAILED"
    OUTPUT_INVALID = "FFMPEG_OUTPUT_INVALID"
    OUTPUT_TOO_LARGE = "FFMPEG_OUTPUT_TOO_LARGE"
    SINK_FAILED = "FFMPEG_SINK_FAILED"


class FFmpegPipeError(RuntimeError):
    """Content-free encoding failure suitable for lifecycle mapping."""

    __slots__ = ("code",)

    def __init__(self, code: FFmpegErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class RawVideoSpec:
    width: int
    height: int
    frame_count: int
    fps: int = _VIDEO_FPS
    pixel_format: str = "rgb24"

    def __post_init__(self) -> None:
        for name in ("width", "height", "frame_count", "fps"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
        if not 2 <= self.width <= 16_384 or self.width % 2:
            raise ValueError("width must be an even integer from 2 to 16384")
        if not 2 <= self.height <= 16_384 or self.height % 2:
            raise ValueError("height must be an even integer from 2 to 16384")
        if self.frame_count <= 0:
            raise ValueError("frame_count must be positive")
        if self.fps != _VIDEO_FPS:
            raise ValueError("only fixed 24 fps input is supported")
        if self.pixel_format != "rgb24":
            raise ValueError("only rgb24 input is supported")

    @property
    def frame_size(self) -> int:
        return self.width * self.height * 3

    @property
    def expected_bytes(self) -> int:
        return self.frame_size * self.frame_count


@dataclass(frozen=True, slots=True)
class RawAudioSpec:
    sample_count: int
    sample_rate: int = _AUDIO_RATE
    channels: int = _AUDIO_CHANNELS
    sample_format: str = "s16le"

    def __post_init__(self) -> None:
        for name in ("sample_count", "sample_rate", "channels"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
        if self.sample_count <= 0:
            raise ValueError("sample_count must be positive")
        if self.sample_rate != _AUDIO_RATE:
            raise ValueError("only fixed 32000 Hz audio is supported")
        if self.channels != _AUDIO_CHANNELS:
            raise ValueError("only fixed stereo audio is supported")
        if self.sample_format != "s16le":
            raise ValueError("only signed 16-bit little-endian audio is supported")

    @property
    def expected_bytes(self) -> int:
        return self.sample_count * self.channels * _BYTES_PER_AUDIO_SAMPLE


@dataclass(frozen=True, slots=True)
class FFmpegPipeConfig:
    video: RawVideoSpec
    audio: RawAudioSpec | None = None
    executable: str = "ffmpeg"
    timeout_seconds: float = 300.0
    max_output_bytes: int = 512 * 1024 * 1024
    output_chunk_bytes: int = _READ_SIZE

    def __post_init__(self) -> None:
        if not isinstance(self.video, RawVideoSpec):
            raise TypeError("video must be RawVideoSpec")
        if self.audio is not None and not isinstance(self.audio, RawAudioSpec):
            raise TypeError("audio must be RawAudioSpec or None")
        if not isinstance(self.executable, str) or not self.executable:
            raise ValueError("FFmpeg executable is invalid")
        if "\x00" in self.executable or os.path.basename(self.executable) != "ffmpeg":
            raise ValueError("FFmpeg executable must be named ffmpeg")
        if isinstance(self.timeout_seconds, bool) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        for name in ("max_output_bytes", "output_chunk_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class EncodingResult:
    size_bytes: int
    video_frames: int
    audio_samples: int


class FFmpegPipeEncoder:
    """Encode fixed-format raw streams with the host CPU FFmpeg binary."""

    def __init__(self, config: FFmpegPipeConfig) -> None:
        if not isinstance(config, FFmpegPipeConfig):
            raise TypeError("config must be FFmpegPipeConfig")
        self.config = config

    def build_command(self, *, audio_fd: int | None = None) -> tuple[str, ...]:
        """Return the invariant FFmpeg argv; no user metadata is accepted."""

        has_audio = self.config.audio is not None
        if has_audio != (audio_fd is not None):
            raise ValueError("audio_fd must match the configured audio stream")
        if audio_fd is not None and (
            isinstance(audio_fd, bool) or not isinstance(audio_fd, int) or audio_fd < 3
        ):
            raise ValueError("audio_fd must be a valid inherited descriptor")

        video = self.config.video
        command = [
            self.config.executable,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            "-protocol_whitelist",
            "pipe",
            "-f",
            "rawvideo",
            "-pixel_format",
            video.pixel_format,
            "-video_size",
            f"{video.width}x{video.height}",
            "-framerate",
            str(video.fps),
            "-i",
            "pipe:0",
        ]
        if has_audio:
            assert self.config.audio is not None and audio_fd is not None
            audio = self.config.audio
            command.extend(
                (
                    "-f",
                    audio.sample_format,
                    "-ar",
                    str(audio.sample_rate),
                    "-ac",
                    str(audio.channels),
                    "-i",
                    f"pipe:{audio_fd}",
                )
            )

        command.extend(
            (
                "-map",
                "0:v:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(_VIDEO_FPS),
                "-g",
                str(_VIDEO_FPS * 2),
            )
        )
        if has_audio:
            command.extend(
                (
                    "-map",
                    "1:a:0",
                    "-c:a",
                    "aac",
                    "-profile:a",
                    "aac_low",
                    "-b:a",
                    "192k",
                    "-ar",
                    str(_AUDIO_RATE),
                    "-ac",
                    str(_AUDIO_CHANNELS),
                    "-shortest",
                )
            )
        else:
            command.append("-an")

        command.extend(
            (
                "-sn",
                "-dn",
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-metadata",
                "title=",
                "-metadata",
                "comment=",
                "-metadata",
                "description=",
                "-metadata",
                "synopsis=",
                "-metadata",
                "creation_time=",
                "-metadata",
                "encoder=",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                "pipe:1",
            )
        )
        return tuple(command)

    async def encode(
        self,
        video_source: ByteSource,
        output_sink: OutputSink,
        *,
        audio_source: ByteSource | None = None,
    ) -> EncodingResult:
        """Encode sources and stream fMP4 chunks into ``output_sink``.

        Source sizes must exactly match their specs.  On any exception the
        child is reaped and all anonymous descriptors are closed.  A caller
        must treat output already accepted by the sink as invalid.
        """

        if not callable(output_sink):
            raise TypeError("output_sink must be callable")
        if self.config.audio is None and audio_source is not None:
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        if self.config.audio is not None and audio_source is None:
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        self._validate_source(video_source)
        if audio_source is not None:
            self._validate_source(audio_source)

        audio_read_fd: int | None = None
        audio_write_fd: int | None = None
        process: asyncio.subprocess.Process | None = None
        tasks: list[asyncio.Task[object]] = []
        try:
            if self.config.audio is not None:
                audio_read_fd, audio_write_fd = os.pipe()
                os.set_inheritable(audio_read_fd, True)
                os.set_blocking(audio_write_fd, False)

            command = self.build_command(audio_fd=audio_read_fd)
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    pass_fds=(() if audio_read_fd is None else (audio_read_fd,)),
                    start_new_session=True,
                )
            except (FileNotFoundError, PermissionError, OSError):
                raise FFmpegPipeError(FFmpegErrorCode.UNAVAILABLE) from None
            finally:
                if audio_read_fd is not None:
                    os.close(audio_read_fd)
                    audio_read_fd = None

            if process.stdin is None or process.stdout is None or process.stderr is None:
                raise FFmpegPipeError(FFmpegErrorCode.PROCESS_FAILED)

            tasks.append(
                asyncio.create_task(
                    self._feed_stdin(
                        process.stdin,
                        video_source,
                        expected_bytes=self.config.video.expected_bytes,
                    )
                )
            )
            if self.config.audio is not None:
                assert audio_source is not None and audio_write_fd is not None
                owned_audio_fd = audio_write_fd
                audio_write_fd = None
                tasks.append(
                    asyncio.create_task(
                        self._feed_fd(
                            owned_audio_fd,
                            audio_source,
                            expected_bytes=self.config.audio.expected_bytes,
                        )
                    )
                )
            output_task = asyncio.create_task(
                self._pump_output(process.stdout, output_sink)
            )
            tasks.extend(
                (
                    output_task,
                    asyncio.create_task(self._discard_stderr(process.stderr)),
                )
            )

            try:
                async with asyncio.timeout(self.config.timeout_seconds):
                    await asyncio.gather(*tasks)
                    # Python 3.13 can race when Process.wait() registers an
                    # exit waiter at the same instant the child callback is
                    # delivered: ``returncode`` becomes available but the new
                    # waiter is never woken.  The public returncode property is
                    # updated by asyncio's child watcher, so bounded cooperative
                    # polling avoids that missed-wakeup path without competing
                    # with the watcher via os.waitpid().
                    await self._wait_for_returncode(process)
            except TimeoutError:
                raise FFmpegPipeError(FFmpegErrorCode.TIMEOUT) from None

            if process.returncode != 0:
                raise FFmpegPipeError(FFmpegErrorCode.PROCESS_FAILED)
            size_bytes = output_task.result()
            return EncodingResult(
                size_bytes=size_bytes,
                video_frames=self.config.video.frame_count,
                audio_samples=(
                    self.config.audio.sample_count
                    if self.config.audio is not None
                    else 0
                ),
            )
        except asyncio.CancelledError:
            if process is not None:
                await self._stop_process(process)
            raise
        except FFmpegPipeError:
            if process is not None:
                await self._stop_process(process)
            raise
        except (BrokenPipeError, ConnectionError, OSError):
            if process is not None:
                await self._stop_process(process)
            raise FFmpegPipeError(FFmpegErrorCode.PROCESS_FAILED) from None
        except Exception:
            if process is not None:
                await self._stop_process(process)
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID) from None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for descriptor in (audio_read_fd, audio_write_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    async def _feed_stdin(
        self,
        writer: asyncio.StreamWriter,
        source: ByteSource,
        *,
        expected_bytes: int,
    ) -> None:
        total = 0
        try:
            async for chunk in self._iter_chunks(source):
                total += len(chunk)
                if total > expected_bytes:
                    raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
                writer.write(chunk)
                await writer.drain()
            if total != expected_bytes:
                raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        finally:
            # ``wait_closed`` on a subprocess stdin transport can wait for the
            # child indefinitely while this coroutine is itself being
            # cancelled.  Closing is enough to deliver EOF; process reaping is
            # owned by ``encode`` and has its own bounded terminate/kill path.
            writer.close()

    async def _feed_fd(
        self,
        descriptor: int,
        source: ByteSource,
        *,
        expected_bytes: int,
    ) -> None:
        total = 0
        try:
            async for chunk in self._iter_chunks(source):
                total += len(chunk)
                if total > expected_bytes:
                    raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
                await self._write_fd(descriptor, chunk)
            if total != expected_bytes:
                raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    async def _pump_output(
        self,
        reader: asyncio.StreamReader,
        sink: OutputSink,
    ) -> int:
        total = 0
        prefix = bytearray()
        pending = bytearray()
        validated = False
        while True:
            chunk = await reader.read(self.config.output_chunk_bytes)
            if not chunk:
                break
            total += len(chunk)
            if total > self.config.max_output_bytes:
                raise FFmpegPipeError(FFmpegErrorCode.OUTPUT_TOO_LARGE)
            if not validated:
                pending.extend(chunk)
                prefix.extend(chunk[: max(0, 12 - len(prefix))])
                if len(prefix) < 12:
                    continue
                if prefix[4:8] != b"ftyp":
                    raise FFmpegPipeError(FFmpegErrorCode.OUTPUT_INVALID)
                validated = True
                await self._call_sink(sink, bytes(pending))
                pending.clear()
            else:
                await self._call_sink(sink, chunk)
        if not validated:
            raise FFmpegPipeError(FFmpegErrorCode.OUTPUT_INVALID)
        return total

    @staticmethod
    async def _discard_stderr(reader: asyncio.StreamReader) -> None:
        while await reader.read(_READ_SIZE):
            pass

    @staticmethod
    async def _call_sink(sink: OutputSink, chunk: bytes) -> None:
        try:
            result = sink(chunk)
            if inspect.isawaitable(result):
                await result
            elif result is not None:
                raise TypeError("output sink must return None or an awaitable")
        except FFmpegPipeError:
            raise
        except Exception:
            raise FFmpegPipeError(FFmpegErrorCode.SINK_FAILED) from None

    @staticmethod
    async def _iter_chunks(source: ByteSource) -> AsyncIterator[bytes]:
        try:
            if isinstance(source, (bytes, bytearray, memoryview)):
                raise TypeError("source must be an iterable of byte chunks")
            if isinstance(source, AsyncIterable):
                async for chunk in source:
                    yield FFmpegPipeEncoder._normalise_chunk(chunk)
                return
            if isinstance(source, Iterable):
                for chunk in source:
                    yield FFmpegPipeEncoder._normalise_chunk(chunk)
                    await asyncio.sleep(0)
                return
            raise TypeError("source must be iterable")
        except FFmpegPipeError:
            raise
        except Exception:
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID) from None

    @staticmethod
    def _normalise_chunk(chunk: object) -> bytes:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        try:
            normalised = bytes(chunk)
        except (TypeError, ValueError):
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID) from None
        if not normalised:
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)
        return normalised

    @staticmethod
    def _validate_source(source: object) -> None:
        if isinstance(source, (bytes, bytearray, memoryview)) or not (
            isinstance(source, Iterable) or isinstance(source, AsyncIterable)
        ):
            raise FFmpegPipeError(FFmpegErrorCode.INPUT_INVALID)

    @staticmethod
    async def _write_fd(descriptor: int, chunk: bytes) -> None:
        loop = asyncio.get_running_loop()
        offset = 0
        while offset < len(chunk):
            try:
                written = os.write(descriptor, chunk[offset:])
            except BlockingIOError:
                ready = loop.create_future()

                def on_writable() -> None:
                    if not ready.done():
                        ready.set_result(None)

                loop.add_writer(descriptor, on_writable)
                try:
                    await ready
                finally:
                    loop.remove_writer(descriptor)
                continue
            if written <= 0:
                raise BrokenPipeError
            offset += written

    @staticmethod
    async def _stop_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            return
        try:
            async with asyncio.timeout(2.0):
                await FFmpegPipeEncoder._wait_for_returncode(process)
                return
        except TimeoutError:
            pass
        try:
            process.kill()
        except ProcessLookupError:
            return
        try:
            async with asyncio.timeout(2.0):
                await FFmpegPipeEncoder._wait_for_returncode(process)
        except TimeoutError:
            # SIGKILL has been sent and asyncio's child watcher owns reaping.
            # Do not turn cleanup into an unbounded shutdown wait.
            return

    @staticmethod
    async def _wait_for_returncode(process: asyncio.subprocess.Process) -> int:
        while process.returncode is None:
            await asyncio.sleep(0.01)
        return process.returncode


__all__ = [
    "ByteSource",
    "EncodingResult",
    "FFmpegErrorCode",
    "FFmpegPipeConfig",
    "FFmpegPipeEncoder",
    "FFmpegPipeError",
    "OutputSink",
    "RawAudioSpec",
    "RawVideoSpec",
]
