from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict
from typing import Any

import pytest

from app.comfy.client import (
    ComfyClientConfig,
    ComfyClientError,
    ComfyErrorCode,
    ComfyHistoryState,
    ComfyQueueCounts,
    ComfyProgressEvent,
    ComfyUIClient,
    ProgressKind,
    ProgressStage,
)
from app.comfy.workflow_compiler import REQUIRED_NODE_TYPES


class FakeTransport:
    def __init__(
        self,
        *,
        responses: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
        messages: list[Mapping[str, Any]] | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.messages = list(messages or [])
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []
        self.websocket_client_ids: list[str] = []
        self.closed = False

    async def request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        self.calls.append((method, path, payload))
        return self.responses.get((method, path), {})

    async def websocket_messages(
        self,
        client_id: str,
    ) -> AsyncIterator[Mapping[str, Any]]:
        self.websocket_client_ids.append(client_id)
        for message in self.messages:
            yield message

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "host",
    ["localhost", "127.0.0.2", "0.0.0.0", "::1", "http://127.0.0.1"],
)
def test_config_rejects_everything_except_literal_ipv4_loopback(host: str) -> None:
    with pytest.raises(ValueError, match="literal 127.0.0.1"):
        ComfyClientConfig(host=host)


async def test_client_exposes_only_narrow_comfy_operations() -> None:
    prompt_id = "00000000-0000-4000-8000-000000000001"
    workflow = {"1": {"class_type": "KnownServerNode", "inputs": {"seed": 7}}}
    fake = FakeTransport(
        responses={
            ("POST", "/prompt"): {"prompt_id": prompt_id, "number": 4},
            ("GET", "/system_stats"): {
                "system": {"os": "must-not-leave-client"},
                "devices": [
                    {
                        "name": "must-not-leave-client",
                        "type": "cuda",
                        "vram_total": 80_000,
                        "vram_free": 60_000,
                    },
                    {"name": "cpu", "type": "cpu"},
                ],
            },
            ("GET", "/object_info"): {
                node_type: {"input": {}} for node_type in REQUIRED_NODE_TYPES
            },
            ("GET", "/queue"): {
                "queue_running": [],
                "queue_pending": [],
            },
        }
    )
    client = ComfyUIClient(client_id="worker_0", transport=fake)

    submission = await client.queue_prompt(workflow, prompt_id=prompt_id)
    await client.interrupt()
    await client.clear_pending_queue()
    queue = await client.queue_counts()
    await client.delete_history("prompt-1")
    await client.clear_history()
    history = await client.history_state("prompt-1")
    await client.free_memory()
    stats = await client.system_stats()
    node_types = await client.require_node_types(REQUIRED_NODE_TYPES)
    await client.aclose()

    assert submission.prompt_id == prompt_id
    assert submission.queue_number == 4
    assert asdict(stats) == {
        "device_count": 2,
        "cuda_device_count": 1,
        "total_vram_bytes": 80_000,
        "free_vram_bytes": 60_000,
    }
    assert node_types == REQUIRED_NODE_TYPES
    assert history is ComfyHistoryState.ABSENT
    assert queue == ComfyQueueCounts(running=0, pending=0)
    assert fake.calls == [
        (
            "POST",
            "/prompt",
            {
                "prompt": workflow,
                "client_id": "worker_0",
                "prompt_id": prompt_id,
            },
        ),
        ("POST", "/interrupt", {}),
        ("POST", "/queue", {"clear": True}),
        ("GET", "/queue", None),
        ("POST", "/history", {"delete": ["prompt-1"]}),
        ("POST", "/history", {"clear": True}),
        ("GET", "/history/prompt-1", None),
        (
            "POST",
            "/free",
            {"unload_models": True, "free_memory": True},
        ),
        ("GET", "/system_stats", None),
        ("GET", "/object_info", None),
    ]
    assert fake.closed is True


async def test_history_state_discards_prompt_graph_and_reports_only_status() -> None:
    secret = "private prompt /persistent/path callback-token"
    fake = FakeTransport(
        responses={
            ("GET", "/history/prompt-1"): {
                "prompt-1": {
                    "prompt": [0, "prompt-1", {"node": {"prompt": secret}}],
                    "status": {"status_str": "success", "completed": True},
                }
            }
        }
    )
    client = ComfyUIClient(transport=fake)

    state = await client.history_state("prompt-1")

    assert state is ComfyHistoryState.SUCCESS
    assert secret not in repr(state)


async def test_history_state_waits_for_private_cleanup_barrier() -> None:
    prompt_id = "00000000-0000-4000-8000-000000000003"
    fake = FakeTransport(
        responses={
            ("GET", f"/history/{prompt_id}"): {
                prompt_id: {
                    "status": {
                        "status_str": "h3_private_cleaning",
                        "completed": False,
                    }
                }
            }
        }
    )

    state = await ComfyUIClient(transport=fake).history_state(prompt_id)

    assert state is ComfyHistoryState.ABSENT


async def test_node_preflight_returns_only_explicit_allowlist() -> None:
    secret = "private-prompt /srv/model traceback.py"
    required = frozenset({"KnownNode", "PrivateVideoStreamOutput"})
    fake = FakeTransport(
        responses={
            ("GET", "/object_info"): {
                "KnownNode": {"description": secret},
                "PrivateVideoStreamOutput": {"output_name": [secret]},
                "UnexpectedDangerousNode": {"path": secret},
            }
        }
    )
    client = ComfyUIClient(transport=fake)

    available = await client.require_node_types(required)

    assert available == required
    assert "UnexpectedDangerousNode" not in repr(available)
    assert secret not in repr(available)
    assert fake.calls == [("GET", "/object_info", None)]


async def test_node_preflight_reports_missing_without_echoing_response() -> None:
    secret = "private-prompt /srv/model traceback.py"
    fake = FakeTransport(
        responses={
            ("GET", "/object_info"): {
                "KnownNode": {"description": secret},
            }
        }
    )
    client = ComfyUIClient(transport=fake)

    with pytest.raises(ComfyClientError) as caught:
        await client.require_node_types({"KnownNode", "MissingPrivateNode"})

    assert caught.value.code is ComfyErrorCode.CAPABILITY_MISMATCH
    assert str(caught.value) == "COMFY_CAPABILITY_MISMATCH"
    assert secret not in repr(caught.value)
    assert "MissingPrivateNode" not in repr(caught.value)


async def test_node_preflight_rejects_malformed_required_metadata() -> None:
    fake = FakeTransport(
        responses={("GET", "/object_info"): {"KnownNode": "sensitive value"}}
    )
    client = ComfyUIClient(transport=fake)

    with pytest.raises(ComfyClientError) as caught:
        await client.require_node_types({"KnownNode"})

    assert caught.value.code is ComfyErrorCode.INVALID_RESPONSE
    assert str(caught.value) == "COMFY_INVALID_RESPONSE"


@pytest.mark.parametrize(
    "required",
    [
        set(),
        "KnownNode",
        {"bad/name"},
        {"1StartsWithDigit"},
        ("KnownNode", "KnownNode"),
    ],
)
async def test_node_preflight_rejects_untrusted_allowlists(
    required: object,
) -> None:
    fake = FakeTransport()
    client = ComfyUIClient(transport=fake)

    with pytest.raises(ValueError):
        await client.require_node_types(required)  # type: ignore[arg-type]

    assert fake.calls == []


async def test_progress_mapping_discards_foreign_and_sensitive_fields() -> None:
    secret = "private-prompt /srv/model traceback.py"
    fake = FakeTransport(
        messages=[
            {"type": "status", "data": {"prompt": secret}},
            {
                "type": "progress",
                "data": {"prompt_id": "other", "value": 99, "max": 100},
            },
            {
                "type": "execution_start",
                "data": {"prompt_id": "wanted", "prompt": secret},
            },
            {
                "type": "progress",
                "data": {
                    "prompt_id": "wanted",
                    "node": "vae",
                    "value": 1,
                    "max": 4,
                    "filename": secret,
                },
            },
            {
                "type": "execution_error",
                "data": {
                    "prompt_id": "wanted",
                    "exception_message": secret,
                    "traceback": [secret],
                },
            },
            {
                "type": "executing",
                "data": {"prompt_id": "wanted", "node": None},
            },
            {
                "type": "progress",
                "data": {"prompt_id": "wanted", "value": 4, "max": 4},
            },
        ]
    )
    client = ComfyUIClient(client_id="safe-client", transport=fake)

    events = [
        event
        async for event in client.progress_events(
            "wanted", stage_by_node={"vae": ProgressStage.VAE_DECODE}
        )
    ]

    assert events == [
        ComfyProgressEvent(ProgressKind.STARTED, ProgressStage.INFERENCE, 0),
        ComfyProgressEvent(ProgressKind.PROGRESS, ProgressStage.VAE_DECODE, 25),
        ComfyProgressEvent(
            ProgressKind.ERROR,
            ProgressStage.INFERENCE,
            error_code="GENERATION_FAILED",
        ),
    ]
    assert secret not in repr(events)
    assert fake.websocket_client_ids == ["safe-client"]


async def test_execution_success_waits_for_post_history_queue_boundary() -> None:
    fake = FakeTransport(
        messages=[
            {"type": "execution_success", "data": {"prompt_id": "wanted"}},
            {
                "type": "executing",
                "data": {"prompt_id": "wanted", "node": None},
            },
        ]
    )
    client = ComfyUIClient(transport=fake)

    events = [event async for event in client.progress_events("wanted")]

    assert events == [
        ComfyProgressEvent(
            ProgressKind.COMPLETED,
            ProgressStage.COMPLETE,
            percent=100,
        )
    ]


async def test_reviewed_private_oom_marker_maps_without_sensitive_fields() -> None:
    secret = "private prompt /model/path traceback.py"
    fake = FakeTransport(
        messages=[
            {
                "type": "execution_error",
                "data": {
                    "prompt_id": "wanted",
                    "exception_type": "H3_PRIVATE_GPU_OOM",
                    "exception_message": secret,
                    "traceback": [secret],
                },
            },
            {
                "type": "executing",
                "data": {"prompt_id": "wanted", "node": None},
            },
        ]
    )
    client = ComfyUIClient(transport=fake)

    events = [event async for event in client.progress_events("wanted")]

    assert events == [
        ComfyProgressEvent(
            ProgressKind.ERROR,
            ProgressStage.INFERENCE,
            error_code="GPU_OOM",
        )
    ]
    assert secret not in repr(events)


async def test_websocket_close_before_terminal_is_a_stable_error() -> None:
    client = ComfyUIClient(transport=FakeTransport(messages=[]))

    with pytest.raises(ComfyClientError) as caught:
        _ = [event async for event in client.progress_events("prompt-1")]

    assert caught.value.code is ComfyErrorCode.CONNECTION_CLOSED
    assert str(caught.value) == "COMFY_CONNECTION_CLOSED"


async def test_loopback_http_transport_posts_json_without_proxy_or_url_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Writer:
        def __init__(self) -> None:
            self.data = bytearray()
            self.closed = False

        def write(self, data: bytes) -> None:
            self.data.extend(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    prompt_id = "00000000-0000-4000-8000-000000000002"
    response = json.dumps({"prompt_id": prompt_id, "number": 0}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(response)}\r\nConnection: close\r\n\r\n".encode()
        + response
    )
    reader.feed_eof()
    writer = Writer()
    connection: dict[str, object] = {}

    async def open_connection(host: str, port: int, **kwargs: object) -> object:
        connection.update(host=host, port=port, kwargs=kwargs)
        return reader, writer

    port = 18_188
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:3128")
    monkeypatch.setenv("ALL_PROXY", "http://192.0.2.2:3128")
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    client = ComfyUIClient(
        ComfyClientConfig(port=port),
        client_id="local-client",
    )
    try:
        submission = await client.queue_prompt(
            {"1": {"class_type": "Fixed"}},
            prompt_id=prompt_id,
        )
    finally:
        await client.aclose()

    assert submission.prompt_id == prompt_id
    head, raw_body = bytes(writer.data).split(b"\r\n\r\n", 1)
    lines = head.decode("ascii").split("\r\n")
    headers = {
        name.lower(): value.strip()
        for name, value in (line.split(":", 1) for line in lines[1:] if line)
    }
    assert connection == {
        "host": "127.0.0.1",
        "port": port,
        "kwargs": {"limit": 64 * 1024},
    }
    assert lines[0] == "POST /prompt HTTP/1.1"
    assert headers["host"] == f"127.0.0.1:{port}"
    assert json.loads(raw_body) == {
        "prompt": {"1": {"class_type": "Fixed"}},
        "client_id": "local-client",
        "prompt_id": prompt_id,
    }
    assert writer.closed is True


async def test_loopback_error_body_is_never_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Writer:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    secret = "prompt text /private/path traceback"
    body = json.dumps({"error": secret}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(
        b"HTTP/1.1 500 Internal Server Error\r\n"
        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    reader.feed_eof()

    async def open_connection(*_args: object, **_kwargs: object) -> object:
        return reader, Writer()

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    client = ComfyUIClient()
    try:
        with pytest.raises(ComfyClientError) as caught:
            await client.interrupt()
    finally:
        await client.aclose()

    assert caught.value.code is ComfyErrorCode.REJECTED
    assert str(caught.value) == "COMFY_REJECTED"
    assert secret not in repr(caught.value)
