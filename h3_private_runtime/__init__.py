"""Collision-free runtime helpers shared with the ComfyUI custom nodes."""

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
