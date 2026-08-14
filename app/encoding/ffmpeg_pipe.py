"""Compatibility import for the uniquely named Worker media runtime.

ComfyUI owns a top-level package named ``app``.  The implementation therefore
lives under ``h3_private_runtime`` so private nodes can import it without
depending on Python path ordering; Gateway callers keep this stable import.
"""

from h3_private_runtime.ffmpeg_pipe import (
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
