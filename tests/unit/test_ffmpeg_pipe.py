from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from app.encoding.ffmpeg_pipe import (
    FFmpegErrorCode,
    FFmpegPipeConfig,
    FFmpegPipeEncoder,
    FFmpegPipeError,
    RawAudioSpec,
    RawVideoSpec,
)


def _input_values(command: tuple[str, ...]) -> list[str]:
    return [command[index + 1] for index, item in enumerate(command) if item == "-i"]


def test_command_is_fixed_cpu_h264_aac_fragmented_mp4_over_pipes() -> None:
    encoder = FFmpegPipeEncoder(
        FFmpegPipeConfig(
            video=RawVideoSpec(width=64, height=48, frame_count=24),
            audio=RawAudioSpec(sample_count=32_000),
        )
    )

    command = encoder.build_command(audio_fd=9)

    assert _input_values(command) == ["pipe:0", "pipe:9"]
    assert command[-1] == "pipe:1"
    assert ("-c:v", "libx264") == (
        command[command.index("-c:v")],
        command[command.index("-c:v") + 1],
    )
    assert ("-c:a", "aac") == (
        command[command.index("-c:a")],
        command[command.index("-c:a") + 1],
    )
    assert command[command.index("-profile:a") + 1] == "aac_low"
    assert command[command.index("-pix_fmt") + 1] == "yuv420p"
    assert command[command.index("-r") + 1] == "24"
    assert command[command.index("-ar", command.index("-c:a")) + 1] == "32000"
    assert command[command.index("-movflags") + 1] == (
        "+frag_keyframe+empty_moov+default_base_moof"
    )
    assert command[command.index("-f", command.index("-movflags")) + 1] == "mp4"
    assert "-map_metadata" in command and command[command.index("-map_metadata") + 1] == "-1"
    assert "-map_chapters" in command and command[command.index("-map_chapters") + 1] == "-1"
    assert "-sn" in command and "-dn" in command
    assert "-hwaccel" not in command
    assert "-init_hw_device" not in command
    assert all(value.startswith("pipe:") for value in _input_values(command))
    assert all("private" not in token for token in command)


def test_specs_reject_non_contract_media_formats() -> None:
    with pytest.raises(ValueError, match="24 fps"):
        RawVideoSpec(width=64, height=48, frame_count=1, fps=30)
    with pytest.raises(ValueError, match="32000"):
        RawAudioSpec(sample_count=1, sample_rate=48_000)
    with pytest.raises(ValueError, match="stereo"):
        RawAudioSpec(sample_count=1, channels=1)
    with pytest.raises(ValueError, match="named ffmpeg"):
        FFmpegPipeConfig(
            video=RawVideoSpec(width=64, height=48, frame_count=1),
            executable="/bin/sh",
        )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
@pytest.mark.parametrize("iteration", range(3))
async def test_synthetic_video_and_audio_are_encoded_entirely_in_memory(
    iteration: int,
) -> None:
    # Each input is deliberately larger than a typical 64 KiB pipe buffer.
    # A sequential "write all video, then all audio" implementation would be
    # liable to deadlock here; the encoder feeds both descriptors concurrently.
    width, height, frames = 64, 48, 24
    samples = 32_000
    video_spec = RawVideoSpec(width=width, height=height, frame_count=frames)
    audio_spec = RawAudioSpec(sample_count=samples)
    encoder = FFmpegPipeEncoder(
        FFmpegPipeConfig(video=video_spec, audio=audio_spec, timeout_seconds=10)
    )
    video = [
        bytes(
            (
                (index * 7 + iteration) % 256,
                (index * 13 + iteration) % 256,
                (index * 19 + iteration) % 256,
            )
        )
        * (width * height)
        for index in range(frames)
    ]
    audio = [b"\x00\x00" * 2 * samples]
    output = bytearray()

    async def sink(chunk: bytes) -> None:
        output.extend(chunk)

    result = await encoder.encode(video, sink, audio_source=audio)

    assert result.size_bytes == len(output) > 0
    assert result.video_frames == frames
    assert result.audio_samples == samples
    assert output[4:8] == b"ftyp"
    assert b"moov" in output
    assert b"moof" in output
    assert b"mdat" in output

    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return
    probe = subprocess.run(
        (
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,r_frame_rate,sample_rate,channels:format_tags",
            "-of",
            "json",
            "pipe:0",
        ),
        input=bytes(output),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=10,
        check=False,
    )
    assert probe.returncode == 0
    payload = json.loads(probe.stdout)
    streams = {stream["codec_name"]: stream for stream in payload["streams"]}
    assert streams["h264"]["r_frame_rate"] == "24/1"
    assert streams["aac"]["sample_rate"] == "32000"
    assert streams["aac"]["channels"] == 2
    tags = payload.get("format", {}).get("tags", {})
    assert "title" not in tags
    assert "comment" not in tags
    assert "description" not in tags
    assert "synopsis" not in tags
    assert "creation_time" not in tags


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
async def test_short_input_fails_closed_with_stable_error() -> None:
    spec = RawVideoSpec(width=16, height=16, frame_count=2)
    encoder = FFmpegPipeEncoder(FFmpegPipeConfig(video=spec, timeout_seconds=10))

    with pytest.raises(FFmpegPipeError) as caught:
        await encoder.encode([b"\x00" * spec.frame_size], lambda _chunk: None)

    assert caught.value.code is FFmpegErrorCode.INPUT_INVALID
    assert str(caught.value) == "FFMPEG_INPUT_INVALID"


async def test_missing_ffmpeg_fails_closed_without_command_details() -> None:
    secret_path = "/definitely-not-present/private/ffmpeg"
    spec = RawVideoSpec(width=16, height=16, frame_count=1)
    encoder = FFmpegPipeEncoder(
        FFmpegPipeConfig(video=spec, executable=secret_path, timeout_seconds=1)
    )

    with pytest.raises(FFmpegPipeError) as caught:
        await encoder.encode([b"\x00" * spec.expected_bytes], lambda _chunk: None)

    assert caught.value.code is FFmpegErrorCode.UNAVAILABLE
    assert str(caught.value) == "FFMPEG_UNAVAILABLE"
    assert secret_path not in repr(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
async def test_sink_failure_is_sanitised_and_aborts_encoding() -> None:
    secret = "destination /private/path failed"
    spec = RawVideoSpec(width=16, height=16, frame_count=1)
    encoder = FFmpegPipeEncoder(FFmpegPipeConfig(video=spec, timeout_seconds=10))

    def sink(_chunk: bytes) -> None:
        raise RuntimeError(secret)

    with pytest.raises(FFmpegPipeError) as caught:
        await encoder.encode([b"\x00" * spec.expected_bytes], sink)

    assert caught.value.code is FFmpegErrorCode.SINK_FAILED
    assert str(caught.value) == "FFMPEG_SINK_FAILED"
    assert secret not in repr(caught.value)
    assert caught.value.__cause__ is None
