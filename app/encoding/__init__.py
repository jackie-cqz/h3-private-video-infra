"""In-memory media encoding adapters."""

from .ffmpeg_pipe import (
    EncodingResult,
    FFmpegErrorCode,
    FFmpegPipeConfig,
    FFmpegPipeEncoder,
    FFmpegPipeError,
    RawAudioSpec,
    RawVideoSpec,
)

__all__ = [
    "EncodingResult",
    "FFmpegErrorCode",
    "FFmpegPipeConfig",
    "FFmpegPipeEncoder",
    "FFmpegPipeError",
    "RawAudioSpec",
    "RawVideoSpec",
]
