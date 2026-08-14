"""Protocol, lifecycle, concurrency, and privacy tests for M2 callbacks."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from uuid import uuid4

import pytest

from app.comfy.workflow_compiler import PrivateCallbackToken
from app.core.job_registry import JobRegistry, JobState
from app.core.result_store import ResultStorageError
from app.worker.callback_server import (
    ABORT_PATH,
    AUTHORIZATION_SCHEME,
    CALLBACK_HOST,
    CALLBACK_PATHS,
    CALLBACK_PORT,
    COMPLETE_PATH,
    MAX_HEADER_BYTES,
    PROGRESS_PATH,
    RESULT_PATH,
    CallbackTerminalKind,
    CallbackBrokerError,
    CallbackTokenAlreadyRegistered,
    CallbackTokenNotRegistered,
    LoopbackCallbackBroker,
)


@dataclass
class FakeRegistry:
    calls: list[tuple[object, ...]] = field(default_factory=list)
    append_gate: asyncio.Event | None = None
    append_error: Exception | None = None
    complete_error: Exception | None = None
    fail_errors: list[Exception] = field(default_factory=list)

    async def update_progress(
        self,
        job_id: str,
        *,
        run_epoch: int,
        stage: str,
        percent: int,
    ) -> None:
        self.calls.append(("progress", job_id, run_epoch, stage, percent))

    async def mark_encoding(self, job_id: str, *, run_epoch: int) -> None:
        self.calls.append(("encoding", job_id, run_epoch))

    async def append_result_chunk(
        self,
        job_id: str,
        *,
        run_epoch: int,
        data: bytes,
    ) -> None:
        if self.append_gate is not None:
            await self.append_gate.wait()
        if self.append_error is not None:
            raise self.append_error
        self.calls.append(("chunk", job_id, run_epoch, data))

    async def complete_result(
        self,
        job_id: str,
        *,
        run_epoch: int,
        metadata: dict[str, object] | None = None,
    ) -> None:
        self.calls.append(("complete", job_id, run_epoch, metadata))
        if self.complete_error is not None:
            raise self.complete_error

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> None:
        self.calls.append(("fail", job_id, run_epoch, error_code))
        if self.fail_errors:
            raise self.fail_errors.pop(0)


def _token() -> PrivateCallbackToken:
    return PrivateCallbackToken.issue()


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


async def _request(
    broker: LoopbackCallbackBroker,
    path: str,
    *,
    token: PrivateCallbackToken | None,
    body: bytes,
    content_type: str = "application/json",
    sequence_header: int | None = None,
    extra_headers: tuple[tuple[str, str], ...] = (),
    method: str = "POST",
) -> int:
    reader = asyncio.StreamReader(limit=MAX_HEADER_BYTES + 1)
    headers = [
        ("Host", f"{CALLBACK_HOST}:{CALLBACK_PORT}"),
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Connection", "close"),
    ]
    if token is not None:
        headers.append(
            (
                "Authorization",
                f"{AUTHORIZATION_SCHEME} {token.get_secret_value()}",
            )
        )
    else:
        headers.append(("Authorization", f"{AUTHORIZATION_SCHEME} invalid"))
    if sequence_header is not None:
        headers.append(("X-H3-Sequence", str(sequence_header)))
    headers.extend(extra_headers)
    raw = [f"{method} {path} HTTP/1.1\r\n".encode("ascii")]
    raw.extend(f"{name}: {value}\r\n".encode("ascii") for name, value in headers)
    raw.append(b"\r\n")
    raw.append(body)
    reader.feed_data(b"".join(raw))
    reader.feed_eof()
    writer = FakeWriter()
    await broker._handle_connection(reader, writer)
    response = bytes(writer.output)
    first_line = response.split(b"\r\n", 1)[0]
    return int(first_line.split(b" ")[1])


class FakeWriter:
    def __init__(self) -> None:
        self.output = bytearray()
        self.closed = False

    def get_extra_info(self, name: str):
        if name == "peername":
            return (CALLBACK_HOST, 54321)
        if name == "sockname":
            return (CALLBACK_HOST, CALLBACK_PORT)
        return None

    def write(self, data: bytes) -> None:
        self.output.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


async def test_happy_path_streams_to_registry_then_revokes_token() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=7)
    try:
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 0, "stage": "inference", "percent": 25}
            ),
        ) == 204
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 1, "stage": "vae_decode", "percent": 75}
            ),
        ) == 204
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 2, "stage": "encoding", "percent": 80}
            ),
        ) == 204
        assert await _request(
            broker,
            RESULT_PATH,
            token=token,
            body=b"private-fmp4-chunk",
            content_type="application/octet-stream",
            sequence_header=3,
        ) == 204
        assert await _request(
            broker,
            COMPLETE_PATH,
            token=token,
            body=_json_bytes({"sequence": 4}),
        ) == 204

        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.COMPLETE
        assert terminal.error_code is None
        assert registry.calls == [
            ("progress", job_id, 7, "inference", 25),
            ("progress", job_id, 7, "vae_decode", 75),
            ("encoding", job_id, 7),
            ("progress", job_id, 7, "encoding", 80),
            ("chunk", job_id, 7, b"private-fmp4-chunk"),
        ]

        await broker.commit(token)
        assert registry.calls == [
            ("progress", job_id, 7, "inference", 25),
            ("progress", job_id, 7, "vae_decode", 75),
            ("encoding", job_id, 7),
            ("progress", job_id, 7, "encoding", 80),
            ("chunk", job_id, 7, b"private-fmp4-chunk"),
            (
                "complete",
                job_id,
                7,
                {"fps": 24, "container": "mp4", "video_codec": "h264"},
            ),
        ]

        # A terminal callback immediately revokes authentication.  Neither a
        # retry nor an abort can commit a second terminal transition.
        assert await _request(
            broker,
            COMPLETE_PATH,
            token=token,
            body=_json_bytes({"sequence": 4}),
        ) == 401
        assert len(registry.calls) == 6
        await broker.unregister(token)
        with pytest.raises(CallbackTokenNotRegistered):
            await broker.wait_terminal(token)
    finally:
        await broker.stop()


async def test_real_registry_reaches_ready_through_callback_protocol() -> None:
    registry = JobRegistry(max_result_bytes=1024)
    created = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="private",
        params={
            "width": 768,
            "height": 768,
            "duration_seconds": 5,
            "steps": 20,
            "seed": 1,
            "audio": False,
        },
    )
    job_id = created.job.job_id
    submission = await registry.submit_job("owner", job_id, queue_seq=1)
    lease = await registry.assign_job(
        job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="h3-0",
    )
    assert lease is not None
    token = _token()
    broker = LoopbackCallbackBroker(registry)
    await broker.register(token, job_id=job_id, run_epoch=lease.run_epoch)
    try:
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 0, "stage": "encoding", "percent": 80}
            ),
        ) == 204
        assert await _request(
            broker,
            RESULT_PATH,
            token=token,
            body=b"fragmented-mp4",
            content_type="application/octet-stream",
            sequence_header=1,
        ) == 204
        assert await _request(
            broker,
            COMPLETE_PATH,
            token=token,
            body=_json_bytes({"sequence": 2}),
        ) == 204

        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        await broker.commit(token)
        snapshot = await registry.get_owned("owner", job_id)
        assert terminal.kind is CallbackTerminalKind.COMPLETE
        assert snapshot.state is JobState.READY
        assert snapshot.progress == {"stage": "complete", "percent": 100}
        assert snapshot.result is not None
        assert snapshot.result.size == len(b"fragmented-mp4")
        assert snapshot.result.metadata == {
            "fps": 24,
            "container": "mp4",
            "video_codec": "h264",
            "width": 768,
            "height": 768,
            "audio": False,
            "storage_mode": "memory",
        }
        reader = await registry.open_result("owner", job_id)
        streamed = b"".join(
            [bytes(part) async for part in reader.iter_chunks()]
        )
        assert streamed == b"fragmented-mp4"
    finally:
        await broker.unregister(token)
        await broker.stop()
        await registry.shutdown()


async def test_real_registry_result_limit_maps_to_stable_error() -> None:
    registry = JobRegistry(max_result_bytes=4)
    created = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="private",
        params={
            "width": 768,
            "height": 768,
            "duration_seconds": 5,
            "steps": 1,
            "seed": 1,
            "audio": False,
        },
    )
    job_id = created.job.job_id
    submission = await registry.submit_job("owner", job_id, queue_seq=1)
    lease = await registry.assign_job(
        job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="h3-0",
    )
    assert lease is not None
    token = _token()
    broker = LoopbackCallbackBroker(registry)
    await broker.register(token, job_id=job_id, run_epoch=lease.run_epoch)
    try:
        assert await _request(
            broker,
            RESULT_PATH,
            token=token,
            body=b"oversized",
            content_type="application/octet-stream",
            sequence_header=0,
        ) == 413
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        snapshot = await registry.get_owned("owner", job_id)
        assert terminal.kind is CallbackTerminalKind.FAILED
        assert terminal.error_code == "RESULT_TOO_LARGE"
        assert snapshot.state is JobState.FAILED
        assert snapshot.error_code == "RESULT_TOO_LARGE"
        assert snapshot.result is None
    finally:
        await broker.unregister(token)
        await broker.stop()
        await registry.shutdown()


async def test_result_storage_failure_is_sanitized_and_revokes_callback() -> None:
    registry = FakeRegistry(
        append_error=ResultStorageError("must never expose a server path")
    )
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=3)
    try:
        assert await _request(
            broker,
            RESULT_PATH,
            token=token,
            body=b"final-mp4-chunk",
            content_type="application/octet-stream",
            sequence_header=0,
        ) == 507
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.FAILED
        assert terminal.error_code == "RESULT_STORAGE_FAILED"
        assert ("fail", job_id, 3, "RESULT_STORAGE_FAILED") in registry.calls
        assert not any("server path" in repr(call) for call in registry.calls)
    finally:
        await broker.unregister(token)


async def test_commit_storage_and_cleanup_failures_retain_identity_for_retry() -> None:
    registry = FakeRegistry(
        complete_error=ResultStorageError("private seal detail"),
        fail_errors=[
            ResultStorageError("private unlink detail"),
            ResultStorageError("private unlink detail"),
        ],
    )
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=31)
    assert await _request(
        broker,
        RESULT_PATH,
        token=token,
        body=b"final-mp4",
        content_type="application/octet-stream",
        sequence_header=0,
    ) == 204
    assert await _request(
        broker,
        COMPLETE_PATH,
        token=token,
        body=_json_bytes({"sequence": 1}),
    ) == 204

    with pytest.raises(CallbackBrokerError, match="commit failed"):
        await broker.commit(token)
    remapped = await broker.wait_terminal(token, timeout_seconds=1)
    assert remapped.kind is CallbackTerminalKind.FAILED
    assert remapped.error_code == "RESULT_STORAGE_FAILED"

    # A failed retry keeps the retired capability/session identity; a later
    # retry can still reach the same registry lease and complete cleanup.
    with pytest.raises(CallbackBrokerError, match="cleanup failed"):
        await broker.unregister(token)
    await broker.unregister(token)
    with pytest.raises(CallbackTokenNotRegistered):
        await broker.wait_terminal(token, timeout_seconds=1)

    failure_calls = [call for call in registry.calls if call[0] == "fail"]
    assert failure_calls == [
        ("fail", job_id, 31, "RESULT_STORAGE_FAILED"),
        ("fail", job_id, 31, "RESULT_STORAGE_FAILED"),
        ("fail", job_id, 31, "RESULT_STORAGE_FAILED"),
    ]
    assert not any("private" in repr(call) for call in registry.calls)


async def test_uncommitted_complete_is_failed_instead_of_published_ready() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=12)
    assert await _request(
        broker,
        RESULT_PATH,
        token=token,
        body=b"partial-fmp4",
        content_type="application/octet-stream",
        sequence_header=0,
    ) == 204
    assert await _request(
        broker,
        COMPLETE_PATH,
        token=token,
        body=_json_bytes({"sequence": 1}),
    ) == 204

    terminal = await broker.wait_terminal(token, timeout_seconds=1)
    assert terminal.kind is CallbackTerminalKind.COMPLETE
    assert not any(call[0] == "complete" for call in registry.calls)

    await broker.unregister(token)

    assert registry.calls[-1] == ("fail", job_id, 12, "ENCODING_FAILED")
    await broker.stop()


async def test_abort_is_whitelisted_terminal_and_token_is_one_use() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=2)
    try:
        assert await _request(
            broker,
            ABORT_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 0, "error_code": "ENCODING_FAILED"}
            ),
        ) == 204
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.ABORTED
        assert terminal.error_code == "ENCODING_FAILED"
        assert registry.calls == [
            ("fail", job_id, 2, "ENCODING_FAILED"),
        ]

        # Re-registering a revoked token is forbidden until its owner removes
        # the session; after removal the capability must still not be reused.
        with pytest.raises(CallbackTokenAlreadyRegistered):
            await broker.register(token, job_id=job_id, run_epoch=3)
        await broker.unregister(token)
        with pytest.raises(CallbackTokenAlreadyRegistered):
            await broker.register(token, job_id=job_id, run_epoch=3)
    finally:
        await broker.stop()


async def test_interrupted_abort_maps_to_stable_public_error_code() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=8)
    try:
        assert await _request(
            broker,
            ABORT_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 0, "error_code": "GENERATION_INTERRUPTED"}
            ),
        ) == 204
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.ABORTED
        assert terminal.error_code == "GENERATION_INTERRUPTED"
        assert registry.calls == [("fail", job_id, 8, "GENERATION_FAILED")]
    finally:
        await broker.unregister(token)
        await broker.stop()


async def test_authenticated_protocol_error_fails_closed_and_no_job_id_route() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=1)
    try:
        # A job identifier is never accepted in the callback URL.
        assert await _request(
            broker,
            f"{PROGRESS_PATH}/{job_id}",
            token=token,
            body=_json_bytes(
                {"sequence": 0, "stage": "inference", "percent": 1}
            ),
        ) == 404
        assert registry.calls == []

        # Exact JSON key and value whitelists reject hidden controls; because
        # the capability was valid, the entire run is failed and revoked.
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {
                    "sequence": 0,
                    "stage": "inference",
                    "percent": 1,
                    "path": "/tmp/output.mp4",
                }
            ),
        ) == 400
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.FAILED
        assert terminal.error_code == "CALLBACK_PROTOCOL_ERROR"
        assert registry.calls == [("fail", job_id, 1, "GENERATION_FAILED")]
    finally:
        await broker.unregister(token)
        await broker.stop()


async def test_duplicate_json_keys_fail_and_revoke_authenticated_session() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=13)
    try:
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=(
                b'{"sequence":0,"stage":"inference","percent":1,'
                b'"percent":2}'
            ),
        ) == 400
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.FAILED
        assert registry.calls == [("fail", job_id, 13, "GENERATION_FAILED")]
    finally:
        await broker.unregister(token)
        await broker.stop()


async def test_duplicate_concurrent_chunk_sequences_abort_partial_result() -> None:
    gate = asyncio.Event()
    registry = FakeRegistry(append_gate=gate)
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=4)
    try:
        first = asyncio.create_task(
            _request(
                broker,
                RESULT_PATH,
                token=token,
                body=b"first",
                content_type="application/octet-stream",
                sequence_header=0,
            )
        )
        await asyncio.sleep(0)
        duplicate = asyncio.create_task(
            _request(
                broker,
                RESULT_PATH,
                token=token,
                body=b"duplicate",
                content_type="application/octet-stream",
                sequence_header=0,
            )
        )
        await asyncio.sleep(0.01)
        gate.set()
        statuses = await asyncio.gather(first, duplicate)
        assert sorted(statuses) == [204, 409]

        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.FAILED
        chunks = [call for call in registry.calls if call[0] == "chunk"]
        failures = [call for call in registry.calls if call[0] == "fail"]
        assert len(chunks) == 1
        assert chunks[0][3] in {b"first", b"duplicate"}
        assert failures == [("fail", job_id, 4, "ENCODING_FAILED")]
    finally:
        await broker.unregister(token)
        await broker.stop()


async def test_header_auth_and_lifecycle_boundaries_are_fail_closed() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=9)
    try:
        valid_body = _json_bytes(
            {"sequence": 0, "stage": "inference", "percent": 1}
        )
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=None,
            body=valid_body,
        ) == 401
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=valid_body,
            extra_headers=(("X-Output-Path", "/tmp/forbidden"),),
        ) == 400
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=valid_body,
            method="GET",
        ) == 405
        assert registry.calls == []
    finally:
        # Removing an active session is itself terminal and cleans registry
        # state rather than silently orphaning a RUNNING job.
        await broker.unregister(token)
        await broker.stop()
    assert registry.calls == [("fail", job_id, 9, "GENERATION_FAILED")]


async def test_active_progress_is_monotonic_below_terminal_percent() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=14)
    try:
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 0, "stage": "inference", "percent": 50}
            ),
        ) == 204
        # Regression and a terminal-looking active percent both revoke the
        # authenticated run instead of publishing ambiguous progress.
        assert await _request(
            broker,
            PROGRESS_PATH,
            token=token,
            body=_json_bytes(
                {"sequence": 1, "stage": "vae_decode", "percent": 100}
            ),
        ) == 400
        terminal = await broker.wait_terminal(token, timeout_seconds=1)
        assert terminal.kind is CallbackTerminalKind.FAILED
        assert registry.calls == [
            ("progress", job_id, 14, "inference", 50),
            ("fail", job_id, 14, "GENERATION_FAILED"),
        ]
    finally:
        await broker.unregister(token)
        await broker.stop()


async def test_stop_revokes_active_session_and_notifies_waiter() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=11)

    waiter = asyncio.create_task(broker.wait_terminal(token, timeout_seconds=1))
    await broker.stop()
    terminal = await waiter

    assert not broker.is_started
    assert terminal.kind is CallbackTerminalKind.FAILED
    assert terminal.error_code == "CALLBACK_SERVER_STOPPED"
    assert registry.calls == [("fail", job_id, 11, "GENERATION_FAILED")]
    await broker.unregister(token)


def test_protocol_constants_expose_only_fixed_content_free_routes() -> None:
    assert CALLBACK_HOST == "127.0.0.1"
    assert CALLBACK_PORT == 9188
    assert CALLBACK_PATHS == {
        PROGRESS_PATH,
        RESULT_PATH,
        COMPLETE_PATH,
        ABORT_PATH,
    }
    assert all("{" not in path and "job" not in path for path in CALLBACK_PATHS)
    assert MAX_HEADER_BYTES == 8192


async def test_registration_rejects_untrusted_identity_and_duplicate_token() -> None:
    broker = LoopbackCallbackBroker(FakeRegistry())
    token = _token()
    job_id = str(uuid4())

    with pytest.raises(ValueError, match="job_id is invalid"):
        await broker.register(token, job_id="../../private", run_epoch=1)
    with pytest.raises(ValueError, match="run_epoch is invalid"):
        await broker.register(
            token,
            job_id=job_id,
            run_epoch=True,  # type: ignore[arg-type]
        )
    await broker.register(token, job_id=job_id, run_epoch=1)
    with pytest.raises(CallbackTokenAlreadyRegistered):
        await broker.register(token, job_id=job_id, run_epoch=1)
    await broker.unregister(token)


async def test_wait_terminal_timeout_does_not_revoke_session() -> None:
    registry = FakeRegistry()
    broker = LoopbackCallbackBroker(registry)
    token = _token()
    job_id = str(uuid4())
    await broker.register(token, job_id=job_id, run_epoch=15)

    with pytest.raises(TimeoutError):
        await broker.wait_terminal(token, timeout_seconds=0.001)
    assert registry.calls == []
    await broker.unregister(token)
    assert registry.calls == [("fail", job_id, 15, "GENERATION_FAILED")]


async def test_start_uses_only_fixed_ipv4_loopback_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeSocket:
        def getsockname(self):
            return (CALLBACK_HOST, CALLBACK_PORT)

    class FakeServer:
        sockets = (FakeSocket(),)

        def close(self) -> None:
            captured["closed"] = True

        async def wait_closed(self) -> None:
            captured["waited"] = True

    async def fake_start_server(callback, **kwargs):
        captured["callback"] = callback
        captured.update(kwargs)
        return FakeServer()

    monkeypatch.setattr(asyncio, "start_server", fake_start_server)
    broker = LoopbackCallbackBroker(FakeRegistry())

    await broker.start()
    assert broker.is_started
    assert captured["host"] == CALLBACK_HOST
    assert captured["port"] == CALLBACK_PORT
    assert captured["family"] == __import__("socket").AF_INET
    assert captured["reuse_port"] is False
    assert captured["reuse_address"] is True
    await broker.start()
    await broker.stop()
    assert captured["closed"] is True
    assert captured["waited"] is True
