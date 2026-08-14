from __future__ import annotations

import ast
import base64
import inspect
import struct
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

import custom_nodes.h3_private_nodes as extension
import custom_nodes.h3_private_nodes.nodes as private_nodes
from app.encoding.ffmpeg_pipe import FFmpegPipeConfig
from app.worker import callback_server
from custom_nodes.h3_private_nodes.nodes import (
    AUTHORIZATION_SCHEME,
    CALLBACK_HOST,
    CALLBACK_PORT,
    PROGRESS_PATH,
    RESULT_ABORT_PATH,
    RESULT_CHUNK_PATH,
    RESULT_COMPLETE_PATH,
    LoopbackCallbackClient,
    PrivateAbortCode,
    PrivateNodeError,
    PrivateNodeErrorCode,
    PrivateProgressBridge,
    PrivateVideoStreamOutput,
)


def _token(byte: bytes = b"n") -> str:
    encoded = base64.urlsafe_b64encode(byte * 32).decode("ascii").rstrip("=")
    return f"h3cb1.{encoded}"


class TensorStub:
    """Small torch-shaped stub that exercises the no-Torch conversion path."""

    def __init__(self, data: list[Any], shape: tuple[int, ...]) -> None:
        self._data = data
        self.shape = shape

    def __getitem__(self, index: int) -> TensorStub:
        return TensorStub(self._data[index], self.shape[1:])

    def tolist(self) -> list[Any]:
        return self._data


@dataclass
class ComponentsStub:
    images: TensorStub
    audio: dict[str, object] | None
    frame_rate: Fraction = Fraction(24, 1)


class VideoStub:
    def __init__(self, components: ComponentsStub) -> None:
        self._components = components

    def get_components(self) -> ComponentsStub:
        return self._components


def _video(*, with_audio: bool = True) -> VideoStub:
    images = TensorStub(
        [
            [
                [[-0.5, 0.0, 0.5], [1.0, 1.5, 0.25]],
                [[0.1, 0.2, 0.3], [0.7, 0.8, 0.9]],
            ],
            [
                [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
                [[0.0, 0.0, 1.0], [1.0, 1.0, 1.0]],
            ],
        ],
        (2, 2, 2, 3),
    )
    audio = None
    if with_audio:
        audio = {
            "waveform": TensorStub([[[0.0, 1.0, -1.0]]], (1, 1, 3)),
            "sample_rate": 32_000,
        }
    return VideoStub(ComponentsStub(images=images, audio=audio))


def test_extension_registers_only_the_three_frozen_private_nodes() -> None:
    assert extension.NODE_CLASS_MAPPINGS == {
        "PrivateMemoryAssetLoad": private_nodes.PrivateMemoryAssetLoad,
        "PrivateProgressBridge": PrivateProgressBridge,
        "PrivateVideoStreamOutput": PrivateVideoStreamOutput,
    }
    assert set(extension.NODE_DISPLAY_NAME_MAPPINGS) == set(
        extension.NODE_CLASS_MAPPINGS
    )
    assert PrivateVideoStreamOutput.OUTPUT_NODE is True
    assert PrivateVideoStreamOutput.RETURN_TYPES == ()

    bridge_inputs = PrivateProgressBridge.INPUT_TYPES()["required"]
    asset_inputs = private_nodes.PrivateMemoryAssetLoad.INPUT_TYPES()["required"]
    output_inputs = PrivateVideoStreamOutput.INPUT_TYPES()["required"]
    assert set(bridge_inputs) == {"video", "callback_token"}
    assert set(asset_inputs) == {"asset_token"}
    assert set(output_inputs) == {"video", "callback_token", "audio_enabled"}
    assert not ({"url", "host", "port", "path", "filename"} & set(output_inputs))


async def test_private_asset_node_fetches_once_decodes_and_wipes_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = bytearray(b"private-image-canary")
    marker = object()

    class FakeAssetClient:
        def __init__(self, token: str) -> None:
            assert token.startswith("h3at1.")

        async def fetch(self) -> bytearray:
            return source

    monkeypatch.setattr(private_nodes, "LoopbackAssetClient", FakeAssetClient)
    monkeypatch.setattr(private_nodes, "_decode_private_image", lambda value: marker)
    token = "h3at1." + base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")

    result = await private_nodes.PrivateMemoryAssetLoad().load(token)

    assert result == (marker,)
    assert source == bytearray()


async def test_private_asset_node_wipes_source_when_decode_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = bytearray(b"invalid-image-canary")

    class FakeAssetClient:
        def __init__(self, _token: str) -> None:
            pass

        async def fetch(self) -> bytearray:
            return source

    def fail_decode(_value: bytearray) -> object:
        raise private_nodes.PrivateNodeError(
            private_nodes.PrivateNodeErrorCode.ASSET_DECODE_FAILED
        )

    monkeypatch.setattr(private_nodes, "LoopbackAssetClient", FakeAssetClient)
    monkeypatch.setattr(private_nodes, "_decode_private_image", fail_decode)

    with pytest.raises(private_nodes.PrivateNodeError) as caught:
        await private_nodes.PrivateMemoryAssetLoad().load(_token(b"a"))

    assert caught.value.code is private_nodes.PrivateNodeErrorCode.ASSET_DECODE_FAILED
    assert source == bytearray()


@pytest.mark.parametrize("value", ["", "h3at1.short", "h3cb1." + "a" * 43])
def test_private_asset_token_rejects_non_capabilities(value: str) -> None:
    with pytest.raises(private_nodes.PrivateNodeError) as caught:
        private_nodes.LoopbackAssetClient(value)
    assert caught.value.code is private_nodes.PrivateNodeErrorCode.ASSET_TOKEN_INVALID


def test_video_and_mono_audio_tensors_convert_to_fixed_raw_formats() -> None:
    video_spec, video_source, audio_spec, audio_source = (
        private_nodes._extract_components(_video(), audio_enabled=True)
    )

    frames = list(video_source)
    assert (video_spec.width, video_spec.height, video_spec.frame_count, video_spec.fps) == (
        2,
        2,
        2,
        24,
    )
    assert frames[0] == bytes(
        [
            0,
            0,
            128,
            255,
            255,
            64,
            26,
            51,
            76,
            178,
            204,
            230,
        ]
    )
    assert all(len(frame) == video_spec.frame_size for frame in frames)
    assert audio_spec is not None
    assert (audio_spec.sample_rate, audio_spec.channels, audio_spec.sample_count) == (
        32_000,
        2,
        3,
    )
    assert audio_source is not None
    pcm = b"".join(audio_source)
    assert struct.unpack("<hhhhhh", pcm) == (
        0,
        0,
        32767,
        32767,
        -32767,
        -32767,
    )


def test_audio_can_be_disabled_without_reading_or_encoding_it() -> None:
    video = _video()
    video._components.audio = {"untrusted": object()}

    _, _, audio_spec, audio_source = private_nodes._extract_components(
        video, audio_enabled=False
    )

    assert audio_spec is None
    assert audio_source is None


@pytest.mark.parametrize(
    ("mutation", "audio_enabled"),
    [
        ("fps", False),
        ("channels", True),
        ("sample_rate", True),
        ("no_audio", True),
    ],
)
def test_invalid_video_or_audio_components_fail_with_content_free_error(
    mutation: str,
    audio_enabled: bool,
) -> None:
    video = _video()
    if mutation == "fps":
        video._components.frame_rate = Fraction(30, 1)
    elif mutation == "channels":
        assert video._components.audio is not None
        video._components.audio["waveform"] = TensorStub(
            [[[], [], []]], (1, 3, 0)
        )
    elif mutation == "sample_rate":
        assert video._components.audio is not None
        video._components.audio["sample_rate"] = 48_000
    else:
        video._components.audio = None

    with pytest.raises(PrivateNodeError) as caught:
        private_nodes._extract_components(video, audio_enabled=audio_enabled)

    assert caught.value.code is PrivateNodeErrorCode.MEDIA_INVALID
    assert str(caught.value) == "PRIVATE_MEDIA_INVALID"


class ReaderStub:
    def __init__(self, status: bytes = b"HTTP/1.1 204 No Content\r\n") -> None:
        self._lines = [status, b"Content-Length: 0\r\n", b"\r\n"]

    async def readline(self) -> bytes:
        return self._lines.pop(0)


class WriterStub:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, value: bytes) -> None:
        self.data.extend(value)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


async def test_callback_uses_only_literal_loopback_and_token_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections: list[tuple[str, int, dict[str, object], WriterStub]] = []

    async def open_connection(
        host: str,
        port: int,
        **kwargs: object,
    ) -> tuple[ReaderStub, WriterStub]:
        writer = WriterStub()
        connections.append((host, port, kwargs, writer))
        return ReaderStub(), writer

    monkeypatch.setattr(private_nodes.asyncio, "open_connection", open_connection)
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:3128")
    token = _token()
    progress_client = LoopbackCallbackClient(token)
    client = LoopbackCallbackClient.for_output(token)

    await progress_client.progress_encoding()
    await client.push_chunk(b"abc")
    await client.complete()

    assert [(host, port) for host, port, _, _ in connections] == [
        (CALLBACK_HOST, CALLBACK_PORT),
        (CALLBACK_HOST, CALLBACK_PORT),
        (CALLBACK_HOST, CALLBACK_PORT),
    ]
    assert all(kwargs == {"limit": 8192} for _, _, kwargs, _ in connections)
    progress_request = bytes(connections[0][3].data)
    chunk_request = bytes(connections[1][3].data)
    complete_request = bytes(connections[2][3].data)
    assert progress_request.startswith(f"POST {PROGRESS_PATH} HTTP/1.1\r\n".encode())
    assert progress_request.endswith(
        b'\r\n\r\n{"sequence":0,"stage":"encoding","percent":80}'
    )
    assert chunk_request.startswith(f"POST {RESULT_CHUNK_PATH} HTTP/1.1\r\n".encode())
    assert (
        f"Authorization: {AUTHORIZATION_SCHEME} {token}\r\n".encode()
        in chunk_request
    )
    assert b"X-H3-Sequence: 1\r\n" in chunk_request
    assert chunk_request.endswith(b"\r\n\r\nabc")
    assert complete_request.startswith(
        f"POST {RESULT_COMPLETE_PATH} HTTP/1.1\r\n".encode()
    )
    assert complete_request.endswith(b'\r\n\r\n{"sequence":2}')
    assert all(writer.closed for _, _, _, writer in connections)
    assert tuple(inspect.signature(LoopbackCallbackClient).parameters) == (
        "callback_token",
    )


async def test_callback_rejects_non_2xx_without_exposing_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = b"HTTP/1.1 403 private-path-and-prompt\r\n"

    async def open_connection(*_args: object, **_kwargs: object) -> object:
        return ReaderStub(secret), WriterStub()

    monkeypatch.setattr(private_nodes.asyncio, "open_connection", open_connection)

    with pytest.raises(PrivateNodeError) as caught:
        await LoopbackCallbackClient(_token()).complete()

    assert caught.value.code is PrivateNodeErrorCode.CALLBACK_FAILED
    assert secret.decode() not in repr(caught.value)


async def test_progress_bridge_is_identity_and_emits_only_sanitized_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, str]] = []

    class CallbackStub:
        def __init__(self, callback_token: str) -> None:
            events.append(("token", callback_token))

        async def progress_encoding(self) -> None:
            events.append(("progress", "ENCODING"))

    monkeypatch.setattr(private_nodes, "LoopbackCallbackClient", CallbackStub)
    video = _video()

    result = await PrivateProgressBridge().bridge(video, _token())

    assert result == (video,)
    assert events == [("token", _token()), ("progress", "ENCODING")]


async def test_output_streams_chunks_then_completes_without_node_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []
    encoder_configs: list[FFmpegPipeConfig] = []

    class CallbackStub:
        def __init__(self, callback_token: str) -> None:
            events.append(("token", callback_token))

        async def push_chunk(self, chunk: bytes) -> None:
            events.append(("chunk", chunk))

        async def complete(self) -> None:
            events.append(("complete", None))

        async def abort(self) -> None:
            events.append(("abort", None))

        @classmethod
        def for_output(cls, callback_token: str) -> CallbackStub:
            return cls(callback_token)

    class EncoderStub:
        def __init__(self, config: FFmpegPipeConfig) -> None:
            encoder_configs.append(config)

        async def encode(
            self,
            video_source: object,
            sink: object,
            *,
            audio_source: object,
        ) -> None:
            assert len(list(video_source)) == 2  # type: ignore[arg-type]
            assert len(b"".join(audio_source)) == 12  # type: ignore[arg-type]
            await sink(b"first")  # type: ignore[operator]
            await sink(b"second")  # type: ignore[operator]

    monkeypatch.setattr(private_nodes, "LoopbackCallbackClient", CallbackStub)
    monkeypatch.setattr(private_nodes, "FFmpegPipeEncoder", EncoderStub)

    result = await PrivateVideoStreamOutput().stream(
        _video(), _token(), audio_enabled=True
    )

    assert result == ()
    assert encoder_configs[0].video.fps == 24
    assert encoder_configs[0].audio is not None
    assert encoder_configs[0].audio.sample_rate == 32_000
    assert encoder_configs[0].audio.channels == 2
    assert events == [
        ("token", _token()),
        ("chunk", b"first"),
        ("chunk", b"second"),
        ("complete", None),
    ]


async def test_any_encoding_failure_sends_abort_and_hides_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    secret = "prompt /srv/private/model traceback"

    class CallbackStub:
        def __init__(self, _callback_token: str) -> None:
            return None

        async def push_chunk(self, _chunk: bytes) -> None:
            events.append("chunk")

        async def complete(self) -> None:
            events.append("complete")

        async def abort(self, error_code: PrivateAbortCode) -> None:
            events.append(f"abort:{error_code.value}")

        @classmethod
        def for_output(cls, callback_token: str) -> CallbackStub:
            return cls(callback_token)

    class EncoderStub:
        def __init__(self, _config: FFmpegPipeConfig) -> None:
            return None

        async def encode(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError(secret)

    monkeypatch.setattr(private_nodes, "LoopbackCallbackClient", CallbackStub)
    monkeypatch.setattr(private_nodes, "FFmpegPipeEncoder", EncoderStub)

    with pytest.raises(PrivateNodeError) as caught:
        await PrivateVideoStreamOutput().stream(
            _video(), _token(), audio_enabled=True
        )

    assert events == ["abort:ENCODING_FAILED"]
    assert caught.value.code is PrivateNodeErrorCode.OUTPUT_FAILED
    assert str(caught.value) == "PRIVATE_OUTPUT_FAILED"
    assert secret not in repr(caught.value)


def test_node_source_has_no_file_preview_or_general_http_client_surface() -> None:
    source_path = Path(private_nodes.__file__ or "")
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots = {
        node.names[0].name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
    } | {
        (node.module or "").split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]

    assert not ({"aiohttp", "httpx", "requests", "urllib", "tempfile", "pathlib"} & imported_roots)
    assert not any(isinstance(call, ast.Name) and call.id == "open" for call in calls)
    assert not any(
        isinstance(call, ast.Attribute)
        and call.attr in {"save", "save_to", "write_bytes", "write_text"}
        for call in calls
    )
    assert "PreviewVideo" not in source
    assert "SaveVideo" not in source


def test_node_wire_constants_match_the_gateway_callback_broker() -> None:
    assert (CALLBACK_HOST, CALLBACK_PORT, AUTHORIZATION_SCHEME) == (
        callback_server.CALLBACK_HOST,
        callback_server.CALLBACK_PORT,
        callback_server.AUTHORIZATION_SCHEME,
    )
    assert {
        PROGRESS_PATH,
        RESULT_CHUNK_PATH,
        RESULT_COMPLETE_PATH,
        RESULT_ABORT_PATH,
    } == callback_server.CALLBACK_PATHS
    assert RESULT_CHUNK_PATH == callback_server.RESULT_PATH
    assert RESULT_COMPLETE_PATH == callback_server.COMPLETE_PATH
    assert RESULT_ABORT_PATH == callback_server.ABORT_PATH
