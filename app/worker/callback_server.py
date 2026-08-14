"""Authenticated, loopback-only callback broker for private ComfyUI nodes.

The broker intentionally implements a very small HTTP/1.1 subset.  It accepts
one request per connection, never logs request data, keeps job identifiers out
of routes, and maps a high-entropy, one-use capability to the current
``(job_id, run_epoch)`` lease. Result bytes are passed straight to the
registry's deployment-selected final-result store; the callback protocol
never accepts or exposes a filesystem path.

Wire protocol (all requests are ``POST`` and close the connection):

* ``/v1/progress`` -- JSON ``sequence``, ``stage`` and ``percent``;
* ``/v1/result`` -- an octet-stream chunk plus ``X-H3-Sequence``;
* ``/v1/complete`` -- JSON containing only ``sequence``;
* ``/v1/abort`` -- JSON ``sequence`` and a fixed ``error_code``.

Every request carries ``Authorization: PrivateCallback <token>``.  A single
global sequence counter makes retries, duplicates, and concurrent reordering
fail closed instead of duplicating result bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import socket
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Mapping, Protocol
from uuid import UUID

from app.comfy.workflow_compiler import (
    InvalidWorkflowParameters,
    PrivateCallbackToken,
)
from app.core.memory_store import BufferLimitExceeded
from app.core.result_store import ResultStorageError


CALLBACK_HOST: Final = "127.0.0.1"
CALLBACK_PORT: Final = 9188
AUTHORIZATION_SCHEME: Final = "PrivateCallback"

MAX_HEADER_BYTES: Final = 8 * 1024
MAX_HEADER_LINE_BYTES: Final = 2 * 1024
MAX_JSON_BODY_BYTES: Final = 1024
MAX_RESULT_CHUNK_BYTES: Final = 1024 * 1024
REQUEST_TIMEOUT_SECONDS: Final = 5.0

PROGRESS_PATH: Final = "/v1/progress"
RESULT_PATH: Final = "/v1/result"
COMPLETE_PATH: Final = "/v1/complete"
ABORT_PATH: Final = "/v1/abort"
CALLBACK_PATHS: Final[frozenset[str]] = frozenset(
    {PROGRESS_PATH, RESULT_PATH, COMPLETE_PATH, ABORT_PATH}
)

_HEADER_NAME = re.compile(r"[a-z0-9-]{1,64}")
_CONTENT_LENGTH = re.compile(r"(?:0|[1-9][0-9]{0,8})")
_SEQUENCE = re.compile(r"(?:0|[1-9][0-9]{0,18})")
_BASE_HEADERS: Final[frozenset[str]] = frozenset(
    {"host", "authorization", "content-type", "content-length", "connection"}
)
_PROGRESS_STAGES: Final[Mapping[str, int]] = {
    "inference": 0,
    "vae_decode": 1,
    "encoding": 2,
}
_ABORT_CODES: Final[frozenset[str]] = frozenset(
    {
        "GENERATION_FAILED",
        "GENERATION_INTERRUPTED",
        "ENCODING_FAILED",
        "RESULT_TOO_LARGE",
    }
)
_ABORT_PUBLIC_CODE: Final[Mapping[str, str]] = {
    "GENERATION_FAILED": "GENERATION_FAILED",
    "GENERATION_INTERRUPTED": "GENERATION_FAILED",
    "ENCODING_FAILED": "ENCODING_FAILED",
    "RESULT_TOO_LARGE": "RESULT_TOO_LARGE",
}


class CallbackRegistry(Protocol):
    """Narrow registry surface used by the callback capability boundary."""

    async def update_progress(
        self,
        job_id: str,
        *,
        run_epoch: int,
        stage: str,
        percent: int,
    ) -> object: ...

    async def mark_encoding(self, job_id: str, *, run_epoch: int) -> object: ...

    async def append_result_chunk(
        self,
        job_id: str,
        *,
        run_epoch: int,
        data: bytes,
    ) -> object: ...

    async def complete_result(
        self,
        job_id: str,
        *,
        run_epoch: int,
        metadata: dict[str, object] | None = None,
    ) -> object: ...

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> object: ...


class CallbackBrokerError(RuntimeError):
    """Content-free base error for trusted broker callers."""


class CallbackTokenAlreadyRegistered(CallbackBrokerError):
    pass


class CallbackTokenNotRegistered(CallbackBrokerError):
    pass


class CallbackTerminalKind(StrEnum):
    COMPLETE = "complete"
    ABORTED = "aborted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class CallbackTerminal:
    """Sanitized terminal notification returned to the owning worker."""

    kind: CallbackTerminalKind
    error_code: str | None = None


@dataclass(slots=True)
class _CallbackSession:
    job_id: str = field(repr=False)
    run_epoch: int
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    terminal_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    terminal: CallbackTerminal | None = None
    active: bool = True
    expected_sequence: int = 0
    encoding_started: bool = False
    result_chunks: int = 0
    committed: bool = False
    cleanup_error_code: str | None = None
    last_progress_percent: int = -1
    last_progress_stage: int = -1


@dataclass(frozen=True, slots=True)
class _Request:
    path: str
    headers: Mapping[str, str]
    body: bytes = field(repr=False)


class _HTTPError(Exception):
    __slots__ = ("status",)

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(str(status))


class _CallbackViolation(Exception):
    __slots__ = ("status",)

    def __init__(self, status: int = 400) -> None:
        self.status = status
        super().__init__(str(status))


_STATUS_TEXT: Final[Mapping[int, str]] = {
    204: "No Content",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    413: "Content Too Large",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
    507: "Insufficient Storage",
}


class LoopbackCallbackBroker:
    """One-process callback capability broker bound to ``127.0.0.1:9188``."""

    def __init__(self, registry: CallbackRegistry) -> None:
        self._registry = registry
        self._sessions: dict[bytes, _CallbackSession] = {}
        self._retired_tokens: set[bytes] = set()
        self._sessions_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._stopping = False
        self._server: asyncio.AbstractServer | None = None
        self._connection_tasks: set[asyncio.Task[Any]] = set()
        self._connection_writers: set[asyncio.StreamWriter] = set()

    @property
    def is_started(self) -> bool:
        return self._server is not None

    async def start(self) -> None:
        """Start the fixed IPv4 loopback listener; repeated starts are safe."""

        async with self._lifecycle_lock:
            if self._server is not None:
                return
            server = await asyncio.start_server(
                self._handle_connection,
                host=CALLBACK_HOST,
                port=CALLBACK_PORT,
                family=socket.AF_INET,
                limit=MAX_HEADER_BYTES + 1,
                reuse_address=True,
                reuse_port=False,
                start_serving=True,
            )
            addresses = {
                sock.getsockname()[:2] for sock in (server.sockets or ())
            }
            if not addresses or addresses != {(CALLBACK_HOST, CALLBACK_PORT)}:
                server.close()
                await server.wait_closed()
                raise CallbackBrokerError("callback listener boundary rejected")
            self._server = server

    async def stop(self) -> None:
        """Close the listener and fail every still-active callback session."""

        async with self._lifecycle_lock:
            server = self._server
            self._server = None
            self._stopping = True
            try:
                if server is not None:
                    server.close()
                    await server.wait_closed()

                writers = tuple(self._connection_writers)
                for writer in writers:
                    writer.close()
                tasks = tuple(
                    task
                    for task in self._connection_tasks
                    if task is not asyncio.current_task()
                )
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                for writer in writers:
                    try:
                        await writer.wait_closed()
                    except (ConnectionError, OSError):
                        pass

                async with self._sessions_lock:
                    sessions = tuple(self._sessions.values())
                for session in sessions:
                    async with session.lock:
                        if session.active:
                            await self._fail_locked(
                                session,
                                error_code="CALLBACK_SERVER_STOPPED",
                            )
                        elif (
                            session.terminal is not None
                            and session.terminal.kind is CallbackTerminalKind.COMPLETE
                            and not session.committed
                        ):
                            await self._fail_uncommitted_complete_locked(session)
                        elif session.job_id:
                            await self._retry_cleanup_locked(session)
            finally:
                self._stopping = False

    async def register(
        self,
        token: PrivateCallbackToken,
        *,
        job_id: str,
        run_epoch: int,
    ) -> None:
        """Register exactly one trusted token for the current registry lease."""

        key = self._token_key(token)
        self._validate_run_identity(job_id, run_epoch)
        session = _CallbackSession(job_id=job_id, run_epoch=run_epoch)
        async with self._sessions_lock:
            if self._stopping:
                raise CallbackBrokerError("callback broker is stopping")
            if key in self._sessions or key in self._retired_tokens:
                raise CallbackTokenAlreadyRegistered(
                    "callback token already registered"
                )
            self._sessions[key] = session

    async def unregister(self, token: PrivateCallbackToken) -> None:
        """Revoke and remove a session, failing it first if still active."""

        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.get(key)
        if session is None:
            raise CallbackTokenNotRegistered("callback token is not registered")
        async with session.lock:
            if session.active:
                await self._fail_locked(session, error_code="CALLBACK_UNREGISTERED")
            elif (
                session.terminal is not None
                and session.terminal.kind is CallbackTerminalKind.COMPLETE
                and not session.committed
            ):
                await self._fail_uncommitted_complete_locked(session)
            elif session.job_id:
                await self._retry_cleanup_locked(session)
            cleanup_pending = bool(session.job_id)
        if cleanup_pending:
            # Keep the token/session identity available for stop/unregister
            # retry. Removing it here would orphan a retained store handle.
            raise CallbackBrokerError("callback result cleanup failed")
        async with self._sessions_lock:
            if self._sessions.get(key) is session:
                self._sessions.pop(key, None)
                self._retired_tokens.add(key)

    async def wait_terminal(
        self,
        token: PrivateCallbackToken,
        *,
        timeout_seconds: float | None = None,
    ) -> CallbackTerminal:
        """Wait for completion/abort without re-enabling a revoked capability."""

        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.get(key)
        if session is None:
            raise CallbackTokenNotRegistered("callback token is not registered")
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool) or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive")
        try:
            if timeout_seconds is None:
                await session.terminal_event.wait()
            else:
                async with asyncio.timeout(timeout_seconds):
                    await session.terminal_event.wait()
        except TimeoutError:
            raise
        terminal = session.terminal
        if terminal is None:  # pragma: no cover - Event/terminal invariant
            raise CallbackBrokerError("terminal callback invariant failed")
        return terminal

    async def commit(self, token: PrivateCallbackToken) -> None:
        """Publish READY after callback and Comfy execution both succeed."""

        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.get(key)
        if session is None:
            raise CallbackTokenNotRegistered("callback token is not registered")
        async with session.lock:
            if (
                session.active
                or session.terminal is None
                or session.terminal.kind is not CallbackTerminalKind.COMPLETE
                or session.committed
                or not session.job_id
            ):
                raise CallbackBrokerError("callback result is not committable")
            try:
                await self._registry.complete_result(
                    session.job_id,
                    run_epoch=session.run_epoch,
                    metadata={"fps": 24, "container": "mp4", "video_codec": "h264"},
                )
            except ResultStorageError:
                await self._fail_uncommitted_complete_locked(
                    session,
                    public_error_code="RESULT_STORAGE_FAILED",
                    terminal_error_code="RESULT_STORAGE_FAILED",
                )
                raise CallbackBrokerError("callback result commit failed") from None
            except Exception:
                await self._fail_uncommitted_complete_locked(
                    session,
                    public_error_code="ENCODING_FAILED",
                    terminal_error_code="CALLBACK_REGISTRY_ERROR",
                )
                raise CallbackBrokerError("callback result commit failed") from None
            session.committed = True
            session.cleanup_error_code = None
            session.job_id = ""

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        # The callback supplied to ``asyncio.start_server`` is synchronous; it
        # returns this coroutine and asyncio schedules it as a Task.  Tests may
        # also await it directly with a tiny writer-shaped stub.
        task = asyncio.current_task()
        if task is not None:
            self._connection_tasks.add(task)
        self._connection_writers.add(writer)
        status = 500
        try:
            peer = writer.get_extra_info("peername")
            local = writer.get_extra_info("sockname")
            if (
                not isinstance(peer, tuple)
                or not peer
                or peer[0] != CALLBACK_HOST
                or not isinstance(local, tuple)
                or local[:2] != (CALLBACK_HOST, CALLBACK_PORT)
            ):
                raise _HTTPError(401)
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                    request = await self._read_request(reader)
                    await self._dispatch(request)
                status = 204
            except TimeoutError:
                status = 408
            except _HTTPError as exc:
                status = exc.status
            except (ConnectionError, OSError, UnicodeError, ValueError):
                status = 400
        except asyncio.CancelledError:
            raise
        except Exception:
            status = 500
        finally:
            try:
                await self._write_response(writer, status)
            except (ConnectionError, OSError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            self._connection_writers.discard(writer)
            if task is not None:
                self._connection_tasks.discard(task)

    async def _read_request(self, reader: asyncio.StreamReader) -> _Request:
        try:
            raw_headers = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError as exc:
            raise _HTTPError(431) from exc
        except asyncio.IncompleteReadError as exc:
            raise _HTTPError(400) from exc
        if len(raw_headers) > MAX_HEADER_BYTES:
            raise _HTTPError(431)
        lines = raw_headers[:-4].split(b"\r\n")
        if not lines or any(len(line) > MAX_HEADER_LINE_BYTES for line in lines):
            raise _HTTPError(431)
        try:
            request_line = lines[0].decode("ascii")
        except UnicodeDecodeError as exc:
            raise _HTTPError(400) from exc
        request_parts = request_line.split(" ")
        if len(request_parts) != 3:
            raise _HTTPError(400)
        method, path, version = request_parts
        if method != "POST":
            raise _HTTPError(405)
        if version != "HTTP/1.1":
            raise _HTTPError(400)
        if path not in CALLBACK_PATHS:
            raise _HTTPError(404)

        headers: dict[str, str] = {}
        for raw_line in lines[1:]:
            if not raw_line or raw_line[:1] in {b" ", b"\t"} or b":" not in raw_line:
                raise _HTTPError(400)
            raw_name, raw_value = raw_line.split(b":", 1)
            try:
                name = raw_name.decode("ascii").lower()
                value = raw_value.decode("ascii").strip(" \t")
            except UnicodeDecodeError as exc:
                raise _HTTPError(400) from exc
            if _HEADER_NAME.fullmatch(name) is None or name in headers:
                raise _HTTPError(400)
            if not value or any(ord(character) < 0x20 for character in value):
                raise _HTTPError(400)
            headers[name] = value

        allowed_headers = (
            _BASE_HEADERS | {"x-h3-sequence"}
            if path == RESULT_PATH
            else _BASE_HEADERS
        )
        if not set(headers) <= allowed_headers:
            raise _HTTPError(400)
        required = _BASE_HEADERS - {"connection"}
        if not required <= set(headers):
            raise _HTTPError(400)
        if headers["host"] != f"{CALLBACK_HOST}:{CALLBACK_PORT}":
            raise _HTTPError(400)
        if headers.get("connection", "close").lower() != "close":
            raise _HTTPError(400)
        content_length_text = headers["content-length"]
        if _CONTENT_LENGTH.fullmatch(content_length_text) is None:
            raise _HTTPError(400)
        content_length = int(content_length_text)
        expected_type = (
            "application/octet-stream" if path == RESULT_PATH else "application/json"
        )
        if headers["content-type"] != expected_type:
            raise _HTTPError(400)
        maximum = (
            MAX_RESULT_CHUNK_BYTES if path == RESULT_PATH else MAX_JSON_BODY_BYTES
        )
        if content_length <= 0:
            raise _HTTPError(400)
        if content_length > maximum:
            raise _HTTPError(413)
        if path == RESULT_PATH:
            self._parse_sequence_header(headers)
        try:
            body = await reader.readexactly(content_length)
        except asyncio.IncompleteReadError as exc:
            raise _HTTPError(400) from exc
        return _Request(path=path, headers=headers, body=body)

    async def _dispatch(self, request: _Request) -> None:
        session = await self._authenticated_session(request.headers)
        async with session.lock:
            if not session.active:
                raise _HTTPError(401)
            try:
                if request.path == PROGRESS_PATH:
                    await self._progress_locked(session, request.body)
                elif request.path == RESULT_PATH:
                    sequence = self._parse_sequence_header(request.headers)
                    await self._result_locked(session, sequence, request.body)
                elif request.path == COMPLETE_PATH:
                    await self._complete_locked(session, request.body)
                elif request.path == ABORT_PATH:
                    await self._abort_locked(session, request.body)
                else:  # pragma: no cover - parser and constant-set invariant
                    raise _CallbackViolation(404)
            except _CallbackViolation as exc:
                await self._fail_locked(session, error_code="CALLBACK_PROTOCOL_ERROR")
                raise _HTTPError(exc.status) from exc
            except BufferLimitExceeded as exc:
                await self._fail_locked(
                    session,
                    error_code="RESULT_TOO_LARGE",
                    public_error_code="RESULT_TOO_LARGE",
                )
                raise _HTTPError(413) from exc
            except ResultStorageError as exc:
                await self._fail_locked(
                    session,
                    error_code="RESULT_STORAGE_FAILED",
                    public_error_code="RESULT_STORAGE_FAILED",
                )
                raise _HTTPError(507) from exc
            except _HTTPError:
                raise
            except asyncio.CancelledError:
                await self._fail_locked(session, error_code="CALLBACK_CANCELLED")
                raise
            except Exception as exc:
                await self._fail_locked(session, error_code="CALLBACK_REGISTRY_ERROR")
                raise _HTTPError(500) from exc

    async def _progress_locked(
        self,
        session: _CallbackSession,
        body: bytes,
    ) -> None:
        payload = self._decode_json_object(body, {"sequence", "stage", "percent"})
        sequence = self._json_integer(payload.get("sequence"), minimum=0)
        self._require_sequence(session, sequence)
        stage = payload.get("stage")
        # READY owns 100%; active worker callbacks are deliberately capped at
        # 99 so they cannot publish a terminal-looking progress value.
        percent = self._json_integer(payload.get("percent"), minimum=0, maximum=99)
        if not isinstance(stage, str) or stage not in _PROGRESS_STAGES:
            raise _CallbackViolation()
        if stage == "encoding" and percent < 80:
            raise _CallbackViolation()
        stage_rank = _PROGRESS_STAGES[stage]
        if (
            stage_rank < session.last_progress_stage
            or percent < session.last_progress_percent
        ):
            raise _CallbackViolation(409)
        if stage == "encoding":
            await self._ensure_encoding_locked(session)
        await self._registry.update_progress(
            session.job_id,
            run_epoch=session.run_epoch,
            stage=stage,
            percent=percent,
        )
        session.last_progress_stage = stage_rank
        session.last_progress_percent = percent
        session.expected_sequence += 1

    async def _result_locked(
        self,
        session: _CallbackSession,
        sequence: int,
        body: bytes,
    ) -> None:
        self._require_sequence(session, sequence)
        if not body:
            raise _CallbackViolation()
        await self._ensure_encoding_locked(session)
        await self._registry.append_result_chunk(
            session.job_id,
            run_epoch=session.run_epoch,
            data=body,
        )
        session.result_chunks += 1
        session.expected_sequence += 1

    async def _complete_locked(
        self,
        session: _CallbackSession,
        body: bytes,
    ) -> None:
        payload = self._decode_json_object(body, {"sequence"})
        sequence = self._json_integer(payload.get("sequence"), minimum=0)
        self._require_sequence(session, sequence)
        if not session.encoding_started or session.result_chunks <= 0:
            raise _CallbackViolation(409)
        session.expected_sequence += 1
        self._set_terminal_locked(
            session,
            CallbackTerminal(CallbackTerminalKind.COMPLETE),
            clear_identity=False,
        )

    async def _abort_locked(
        self,
        session: _CallbackSession,
        body: bytes,
    ) -> None:
        payload = self._decode_json_object(body, {"sequence", "error_code"})
        sequence = self._json_integer(payload.get("sequence"), minimum=0)
        self._require_sequence(session, sequence)
        error_code = payload.get("error_code")
        if not isinstance(error_code, str) or error_code not in _ABORT_CODES:
            raise _CallbackViolation()
        await self._registry.fail_job(
            session.job_id,
            run_epoch=session.run_epoch,
            error_code=_ABORT_PUBLIC_CODE[error_code],
        )
        session.expected_sequence += 1
        self._set_terminal_locked(
            session,
            CallbackTerminal(CallbackTerminalKind.ABORTED, error_code),
        )

    async def _ensure_encoding_locked(self, session: _CallbackSession) -> None:
        if session.encoding_started:
            return
        await self._registry.mark_encoding(
            session.job_id,
            run_epoch=session.run_epoch,
        )
        session.encoding_started = True

    async def _fail_locked(
        self,
        session: _CallbackSession,
        *,
        error_code: str,
        public_error_code: str | None = None,
    ) -> None:
        if not session.active:
            return
        if public_error_code is None:
            public_error_code = (
                "ENCODING_FAILED"
                if session.encoding_started or session.result_chunks > 0
                else "GENERATION_FAILED"
            )
        try:
            await self._registry.fail_job(
                session.job_id,
                run_epoch=session.run_epoch,
                error_code=public_error_code,
            )
        except ResultStorageError:
            # The registry has already made the job terminal and retained its
            # storage handle. Preserve the lease identity so unregister/stop
            # can retry cleanup without re-enabling the HTTP capability.
            session.cleanup_error_code = "RESULT_STORAGE_FAILED"
            self._set_terminal_locked(
                session,
                CallbackTerminal(
                    CallbackTerminalKind.FAILED,
                    "RESULT_STORAGE_FAILED",
                ),
                clear_identity=False,
            )
            return
        except Exception:
            session.cleanup_error_code = public_error_code
            self._set_terminal_locked(
                session,
                CallbackTerminal(CallbackTerminalKind.FAILED, error_code),
                clear_identity=False,
            )
            return
        session.cleanup_error_code = None
        self._set_terminal_locked(
            session,
            CallbackTerminal(CallbackTerminalKind.FAILED, error_code),
        )

    async def _fail_uncommitted_complete_locked(
        self,
        session: _CallbackSession,
        *,
        public_error_code: str = "ENCODING_FAILED",
        terminal_error_code: str | None = None,
    ) -> bool:
        if session.committed or not session.job_id:
            return True
        try:
            await self._registry.fail_job(
                session.job_id,
                run_epoch=session.run_epoch,
                error_code=public_error_code,
            )
        except ResultStorageError:
            session.cleanup_error_code = "RESULT_STORAGE_FAILED"
            session.terminal = CallbackTerminal(
                CallbackTerminalKind.FAILED,
                "RESULT_STORAGE_FAILED",
            )
            session.terminal_event.set()
            return False
        except Exception:
            session.cleanup_error_code = public_error_code
            if terminal_error_code is not None:
                session.terminal = CallbackTerminal(
                    CallbackTerminalKind.FAILED,
                    terminal_error_code,
                )
                session.terminal_event.set()
            return False
        session.cleanup_error_code = None
        if terminal_error_code is not None:
            session.terminal = CallbackTerminal(
                CallbackTerminalKind.FAILED,
                terminal_error_code,
            )
            session.terminal_event.set()
        session.job_id = ""
        return True

    async def _retry_cleanup_locked(self, session: _CallbackSession) -> bool:
        """Retry a terminal registry cleanup while keeping capability revoked."""

        if not session.job_id:
            return True
        public_error_code = session.cleanup_error_code or "ENCODING_FAILED"
        try:
            await self._registry.fail_job(
                session.job_id,
                run_epoch=session.run_epoch,
                error_code=public_error_code,
            )
        except ResultStorageError:
            session.cleanup_error_code = "RESULT_STORAGE_FAILED"
            session.terminal = CallbackTerminal(
                CallbackTerminalKind.FAILED,
                "RESULT_STORAGE_FAILED",
            )
            session.terminal_event.set()
            return False
        except Exception:
            return False
        session.cleanup_error_code = None
        session.job_id = ""
        return True

    @staticmethod
    def _set_terminal_locked(
        session: _CallbackSession,
        terminal: CallbackTerminal,
        *,
        clear_identity: bool = True,
    ) -> None:
        if not session.active:
            return
        session.active = False
        if clear_identity:
            session.job_id = ""
        session.terminal = terminal
        session.terminal_event.set()

    async def _authenticated_session(
        self,
        headers: Mapping[str, str],
    ) -> _CallbackSession:
        authorization = headers.get("authorization", "")
        prefix = f"{AUTHORIZATION_SCHEME} "
        if not authorization.startswith(prefix):
            raise _HTTPError(401)
        secret = authorization[len(prefix) :]
        if not secret or " " in secret:
            raise _HTTPError(401)
        try:
            token = PrivateCallbackToken.from_secret(secret)
        except InvalidWorkflowParameters as exc:
            raise _HTTPError(401) from exc
        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.get(key)
        if session is None:
            raise _HTTPError(401)
        return session

    @staticmethod
    def _decode_json_object(body: bytes, required_keys: set[str]) -> dict[str, Any]:
        def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise _CallbackViolation()
                result[key] = value
            return result

        def reject_constant(_value: str) -> object:
            raise _CallbackViolation()

        try:
            value = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=reject_duplicate_keys,
                parse_constant=reject_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, _CallbackViolation):
            raise _CallbackViolation() from None
        if not isinstance(value, dict) or set(value) != required_keys:
            raise _CallbackViolation()
        if any(not isinstance(key, str) for key in value):
            raise _CallbackViolation()
        return value

    @staticmethod
    def _json_integer(
        value: object,
        *,
        minimum: int,
        maximum: int = (2**63) - 1,
    ) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise _CallbackViolation()
        return value

    @staticmethod
    def _parse_sequence_header(headers: Mapping[str, str]) -> int:
        value = headers.get("x-h3-sequence", "")
        if _SEQUENCE.fullmatch(value) is None:
            raise _HTTPError(400)
        parsed = int(value)
        if parsed > (2**63) - 1:
            raise _HTTPError(400)
        return parsed

    @staticmethod
    def _require_sequence(session: _CallbackSession, sequence: int) -> None:
        if sequence != session.expected_sequence:
            raise _CallbackViolation(409)

    @staticmethod
    def _token_key(token: PrivateCallbackToken) -> bytes:
        if not isinstance(token, PrivateCallbackToken):
            raise TypeError("token must be PrivateCallbackToken")
        return hashlib.sha256(token.get_secret_value().encode("ascii")).digest()

    @staticmethod
    def _validate_run_identity(job_id: str, run_epoch: int) -> None:
        if not isinstance(job_id, str) or len(job_id) > 36:
            raise ValueError("job_id is invalid")
        try:
            parsed = UUID(job_id)
        except (ValueError, AttributeError, TypeError):
            raise ValueError("job_id is invalid") from None
        if str(parsed) != job_id:
            raise ValueError("job_id is invalid")
        if type(run_epoch) is not int or run_epoch <= 0:
            raise ValueError("run_epoch is invalid")

    @staticmethod
    async def _write_response(writer: asyncio.StreamWriter, status: int) -> None:
        reason = _STATUS_TEXT.get(status, _STATUS_TEXT[500])
        response = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n"
            "Cache-Control: no-store\r\n"
            "X-Content-Type-Options: nosniff\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(response)
        await writer.drain()


__all__ = [
    "ABORT_PATH",
    "AUTHORIZATION_SCHEME",
    "CALLBACK_HOST",
    "CALLBACK_PATHS",
    "CALLBACK_PORT",
    "COMPLETE_PATH",
    "CallbackBrokerError",
    "CallbackRegistry",
    "CallbackTerminal",
    "CallbackTerminalKind",
    "CallbackTokenAlreadyRegistered",
    "CallbackTokenNotRegistered",
    "LoopbackCallbackBroker",
    "MAX_HEADER_BYTES",
    "MAX_JSON_BODY_BYTES",
    "MAX_RESULT_CHUNK_BYTES",
    "PROGRESS_PATH",
    "RESULT_PATH",
]
