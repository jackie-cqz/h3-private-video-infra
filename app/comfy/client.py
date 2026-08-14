"""Narrow, loopback-only client for a headless ComfyUI worker.

The public client intentionally exposes only the server routes required by the
PRD.  It does not expose the default upload routes, arbitrary URL access, or a
generic HTTP method.  The built-in transport uses ``asyncio.open_connection``
directly, so proxy environment variables cannot redirect user content.

Raw ComfyUI errors and WebSocket payloads may contain prompts, node definitions,
paths, or tracebacks.  They are never included in raised exceptions.  Progress
messages are converted to a fixed, content-free schema before leaving this
module.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import struct
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol
from urllib.parse import quote
from uuid import UUID, uuid4


_LOOPBACK: Final = ipaddress.IPv4Address("127.0.0.1")
_OPAQUE_ID: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CLIENT_ID: Final = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_NODE_TYPE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
_MAX_REQUIRED_NODE_TYPES: Final = 256
_HEADER_END: Final = b"\r\n\r\n"
_WS_GUID: Final = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ComfyErrorCode(StrEnum):
    UNAVAILABLE = "COMFY_UNAVAILABLE"
    TIMEOUT = "COMFY_TIMEOUT"
    REJECTED = "COMFY_REJECTED"
    PROTOCOL = "COMFY_PROTOCOL_ERROR"
    RESPONSE_TOO_LARGE = "COMFY_RESPONSE_TOO_LARGE"
    INVALID_RESPONSE = "COMFY_INVALID_RESPONSE"
    CONNECTION_CLOSED = "COMFY_CONNECTION_CLOSED"
    CAPABILITY_MISMATCH = "COMFY_CAPABILITY_MISMATCH"


class ComfyClientError(RuntimeError):
    """Content-free ComfyUI failure suitable for lifecycle mapping."""

    __slots__ = ("code",)

    def __init__(self, code: ComfyErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class ComfyClientConfig:
    host: str = "127.0.0.1"
    port: int = 8188
    request_timeout_seconds: float = 10.0
    websocket_connect_timeout_seconds: float = 10.0
    websocket_message_timeout_seconds: float = 300.0
    max_header_bytes: int = 64 * 1024
    max_response_bytes: int = 4 * 1024 * 1024
    max_websocket_message_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError as exc:
            raise ValueError("ComfyUI host must be the literal 127.0.0.1") from exc
        if address != _LOOPBACK or self.host != "127.0.0.1":
            raise ValueError("ComfyUI host must be the literal 127.0.0.1")
        if not 1 <= self.port <= 65535:
            raise ValueError("ComfyUI port is outside the valid range")
        for field_name in (
            "request_timeout_seconds",
            "websocket_connect_timeout_seconds",
            "websocket_message_timeout_seconds",
            "max_header_bytes",
            "max_response_bytes",
            "max_websocket_message_bytes",
        ):
            if getattr(self, field_name) <= 0:
                raise ValueError(f"{field_name} must be positive")


@dataclass(frozen=True, slots=True)
class PromptSubmission:
    prompt_id: str
    queue_number: int | None


@dataclass(frozen=True, slots=True)
class ComfySystemStats:
    """Sanitised subset of ``/system_stats`` used for worker health."""

    device_count: int
    cuda_device_count: int
    total_vram_bytes: int
    free_vram_bytes: int


class ComfyHistoryState(StrEnum):
    ABSENT = "absent"
    SUCCESS = "success"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ComfyQueueCounts:
    running: int
    pending: int


class ProgressKind(StrEnum):
    STARTED = "started"
    PROGRESS = "progress"
    COMPLETED = "completed"
    ERROR = "error"
    INTERRUPTED = "interrupted"


class ProgressStage(StrEnum):
    INFERENCE = "inference"
    VAE_DECODE = "vae_decode"
    ENCODING = "encoding"
    COMPLETE = "complete"


@dataclass(frozen=True, slots=True)
class ComfyProgressEvent:
    kind: ProgressKind
    stage: ProgressStage
    percent: int | None = None
    error_code: str | None = None


class ComfyTransport(Protocol):
    async def request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]: ...

    def websocket_messages(self, client_id: str) -> AsyncIterator[Mapping[str, Any]]: ...

    async def aclose(self) -> None: ...


def _valid_opaque_id(value: object) -> bool:
    return isinstance(value, str) and _OPAQUE_ID.fullmatch(value) is not None


def _valid_prompt_id(value: object) -> bool:
    """Match pinned ComfyUI's canonical UUID job-id requirement."""

    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _safe_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def map_progress_message(
    message: Mapping[str, Any],
    *,
    expected_prompt_id: str,
    stage_by_node: Mapping[str, ProgressStage] | None = None,
) -> ComfyProgressEvent | None:
    """Convert a raw WS message to a fixed, non-sensitive event.

    Unknown messages, messages for other prompts, node outputs, queue status,
    previews, traceback fields, and exception messages are discarded.
    """

    message_type = message.get("type")
    data = message.get("data")
    if not isinstance(message_type, str) or not isinstance(data, Mapping):
        return None
    prompt_id = data.get("prompt_id")
    if prompt_id != expected_prompt_id:
        return None

    if message_type == "execution_start":
        return ComfyProgressEvent(
            kind=ProgressKind.STARTED,
            stage=ProgressStage.INFERENCE,
            percent=0,
        )

    if message_type == "progress":
        current = _safe_int(data.get("value"))
        total = _safe_int(data.get("max"))
        if current is None or total is None or total <= 0:
            return None
        node = data.get("node")
        stage = ProgressStage.INFERENCE
        if isinstance(node, str) and stage_by_node is not None:
            candidate = stage_by_node.get(node)
            if isinstance(candidate, ProgressStage):
                stage = candidate
        percent = max(0, min(100, int(current * 100 / total)))
        return ComfyProgressEvent(
            kind=ProgressKind.PROGRESS,
            stage=stage,
            percent=percent,
        )

    if message_type in {"execution_success", "executing"}:
        if message_type == "executing" and data.get("node") is not None:
            return None
        return ComfyProgressEvent(
            kind=ProgressKind.COMPLETED,
            stage=ProgressStage.COMPLETE,
            percent=100,
        )

    if message_type == "execution_interrupted":
        return ComfyProgressEvent(
            kind=ProgressKind.INTERRUPTED,
            stage=ProgressStage.INFERENCE,
            error_code="GENERATION_INTERRUPTED",
        )

    if message_type == "execution_error":
        # The reviewed private ComfyUI patch exposes exactly one safe error
        # category.  Ignore every other raw field because exception text and
        # tracebacks may contain prompts, paths, or media-derived values.
        error_code = (
            "GPU_OOM"
            if data.get("exception_type") == "H3_PRIVATE_GPU_OOM"
            else "GENERATION_FAILED"
        )
        return ComfyProgressEvent(
            kind=ProgressKind.ERROR,
            stage=ProgressStage.INFERENCE,
            error_code=error_code,
        )
    return None


class ComfyUIClient:
    """Route-limited client for exactly one loopback ComfyUI worker."""

    def __init__(
        self,
        config: ComfyClientConfig | None = None,
        *,
        client_id: str | None = None,
        transport: ComfyTransport | None = None,
    ) -> None:
        self.config = config or ComfyClientConfig()
        resolved_client_id = client_id or uuid4().hex
        if _CLIENT_ID.fullmatch(resolved_client_id) is None:
            raise ValueError("ComfyUI client_id is invalid")
        self.client_id = resolved_client_id
        self._transport = transport or _LoopbackTransport(self.config)

    async def queue_prompt(
        self,
        workflow: Mapping[str, Any],
        *,
        prompt_id: str | None = None,
    ) -> PromptSubmission:
        """Submit a server-compiled workflow via ``POST /prompt``."""

        if not isinstance(workflow, Mapping) or not workflow:
            raise ValueError("workflow must be a non-empty mapping")
        requested_prompt_id = prompt_id or str(uuid4())
        if not _valid_prompt_id(requested_prompt_id):
            raise ValueError("prompt_id is invalid")
        response = await self._transport.request_json(
            "POST",
            "/prompt",
            {
                "prompt": workflow,
                "client_id": self.client_id,
                "prompt_id": requested_prompt_id,
            },
        )
        prompt_id = response.get("prompt_id")
        if not _valid_prompt_id(prompt_id) or prompt_id != requested_prompt_id:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        node_errors = response.get("node_errors")
        if isinstance(node_errors, Mapping) and node_errors:
            raise ComfyClientError(ComfyErrorCode.REJECTED)
        number = response.get("number")
        queue_number = _safe_int(number) if number is not None else None
        if number is not None and queue_number is None:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        return PromptSubmission(prompt_id=prompt_id, queue_number=queue_number)

    async def interrupt(self) -> None:
        await self._transport.request_json("POST", "/interrupt", {})

    async def clear_pending_queue(self) -> None:
        await self._transport.request_json("POST", "/queue", {"clear": True})

    async def queue_counts(self) -> ComfyQueueCounts:
        """Return counts only; discard every graph and identifier from /queue."""

        response = await self._transport.request_json("GET", "/queue")
        if set(response) != {"queue_running", "queue_pending"}:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        running = response.get("queue_running")
        pending = response.get("queue_pending")
        if not isinstance(running, list) or not isinstance(pending, list):
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        if len(running) > 1 or len(pending) > 10_000:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        return ComfyQueueCounts(running=len(running), pending=len(pending))

    async def delete_history(self, prompt_id: str) -> None:
        if not _valid_opaque_id(prompt_id):
            raise ValueError("prompt_id is invalid")
        await self._transport.request_json(
            "POST",
            "/history",
            {"delete": [prompt_id]},
        )

    async def clear_history(self) -> None:
        """Clear orphaned history on the dedicated single-concurrency Worker."""

        await self._transport.request_json("POST", "/history", {"clear": True})

    async def history_state(self, prompt_id: str) -> ComfyHistoryState:
        """Read only the terminal state of one history record, discarding content."""

        if not _valid_opaque_id(prompt_id):
            raise ValueError("prompt_id is invalid")
        response = await self._transport.request_json(
            "GET", f"/history/{quote(prompt_id, safe='')}"
        )
        if not response:
            return ComfyHistoryState.ABSENT
        if set(response) != {prompt_id}:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        record = response.get(prompt_id)
        if not isinstance(record, Mapping):
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        status = record.get("status")
        if not isinstance(status, Mapping):
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        status_text = status.get("status_str")
        completed = status.get("completed")
        if status_text == "h3_private_cleaning" and completed is False:
            # The pinned Worker publishes terminal status only after its
            # prompt/cache/local-reference cleanup barrier.
            return ComfyHistoryState.ABSENT
        if status_text == "success" and completed is True:
            return ComfyHistoryState.SUCCESS
        if status_text == "error" and type(completed) is bool:
            return ComfyHistoryState.ERROR
        raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)

    async def free_memory(
        self,
        *,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> None:
        if not isinstance(unload_models, bool) or not isinstance(free_memory, bool):
            raise TypeError("free flags must be bool")
        if not unload_models and not free_memory:
            raise ValueError("at least one free action must be requested")
        await self._transport.request_json(
            "POST",
            "/free",
            {"unload_models": unload_models, "free_memory": free_memory},
        )

    async def system_stats(self) -> ComfySystemStats:
        response = await self._transport.request_json("GET", "/system_stats")
        devices = response.get("devices")
        if not isinstance(devices, list):
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        cuda_count = total_vram = free_vram = 0
        for device in devices:
            if not isinstance(device, Mapping):
                raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
            device_type = device.get("type")
            if device_type != "cuda":
                continue
            total = _safe_int(device.get("vram_total"))
            free = _safe_int(device.get("vram_free"))
            if total is None or free is None or free > total:
                raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
            cuda_count += 1
            total_vram += total
            free_vram += free
        return ComfySystemStats(
            device_count=len(devices),
            cuda_device_count=cuda_count,
            total_vram_bytes=total_vram,
            free_vram_bytes=free_vram,
        )

    async def require_node_types(
        self,
        required_node_types: Collection[str],
    ) -> frozenset[str]:
        """Verify a trusted node allowlist against loopback ``/object_info``.

        Only caller-supplied, syntactically valid node types are inspected and
        returned.  Unexpected node names and all node metadata are discarded;
        capability failures never echo response content or node names.
        """

        if (
            isinstance(required_node_types, (str, bytes, Mapping))
            or not isinstance(required_node_types, Collection)
            or not 1 <= len(required_node_types) <= _MAX_REQUIRED_NODE_TYPES
        ):
            raise ValueError("required_node_types must be a bounded collection")
        try:
            required = frozenset(required_node_types)
        except TypeError:
            raise ValueError("required_node_types contains an invalid entry") from None
        if len(required) != len(required_node_types) or any(
            not isinstance(node_type, str)
            or _NODE_TYPE.fullmatch(node_type) is None
            for node_type in required
        ):
            raise ValueError("required_node_types contains an invalid entry")

        response = await self._transport.request_json("GET", "/object_info")
        missing = False
        for node_type in required:
            if node_type not in response:
                missing = True
                continue
            if not isinstance(response[node_type], Mapping):
                raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        if missing:
            raise ComfyClientError(ComfyErrorCode.CAPABILITY_MISMATCH)
        return required

    async def progress_events(
        self,
        prompt_id: str,
        *,
        stage_by_node: Mapping[str, ProgressStage] | None = None,
    ) -> AsyncIterator[ComfyProgressEvent]:
        """Yield sanitised events until one terminal event is observed."""

        if not _valid_opaque_id(prompt_id):
            raise ValueError("prompt_id is invalid")
        safe_stage_map: Mapping[str, ProgressStage] | None = None
        if stage_by_node is not None:
            copied: dict[str, ProgressStage] = {}
            for node_id, stage in stage_by_node.items():
                if not _valid_opaque_id(node_id) or not isinstance(stage, ProgressStage):
                    raise ValueError("stage_by_node contains an invalid entry")
                copied[node_id] = stage
            safe_stage_map = MappingProxyType(copied)

        terminal_seen = False
        pending_terminal: ComfyProgressEvent | None = None
        async for message in self._transport.websocket_messages(self.client_id):
            event = map_progress_message(
                message,
                expected_prompt_id=prompt_id,
                stage_by_node=safe_stage_map,
            )
            if event is None:
                continue
            if event.kind in {ProgressKind.ERROR, ProgressKind.INTERRUPTED}:
                # ComfyUI emits execution_error/interrupted before its queue
                # thread writes the final history record.  Keep only the
                # sanitised terminal classification until the post-task_done
                # ``executing(node=None)`` boundary arrives.
                pending_terminal = event
                continue
            if event.kind is ProgressKind.COMPLETED:
                message_type = message.get("type")
                data = message.get("data")
                if (
                    message_type != "executing"
                    or not isinstance(data, Mapping)
                    or data.get("node", object()) is not None
                ):
                    # execution_success is emitted inside PromptExecutor,
                    # before main.py persists history.  It is not a cleanup
                    # barrier and cannot finish the private lifecycle.
                    continue
                yield pending_terminal or event
                terminal_seen = True
                break
            yield event
        if not terminal_seen:
            raise ComfyClientError(ComfyErrorCode.CONNECTION_CLOSED)

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def __aenter__(self) -> ComfyUIClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


class _LoopbackTransport:
    """Minimal HTTP/1.1 + RFC6455 transport bound to one literal address."""

    __slots__ = ("_config", "_closed")

    def __init__(self, config: ComfyClientConfig) -> None:
        # Config performs the literal-address check.  Recheck here so a future
        # alternate config implementation cannot silently weaken the boundary.
        if config.host != "127.0.0.1":
            raise ValueError("ComfyUI transport requires 127.0.0.1")
        self._config = config
        self._closed = False

    async def request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        if self._closed:
            raise ComfyClientError(ComfyErrorCode.CONNECTION_CLOSED)
        fixed_route = (method, path) in {
            ("POST", "/prompt"),
            ("POST", "/interrupt"),
            ("POST", "/queue"),
            ("POST", "/history"),
            ("POST", "/free"),
            ("GET", "/system_stats"),
            ("GET", "/object_info"),
            ("GET", "/queue"),
        }
        history_route = False
        if method == "GET" and path.startswith("/history/"):
            encoded_id = path[len("/history/") :]
            history_route = bool(
                encoded_id
                and len(encoded_id) <= 384
                and re.fullmatch(r"[A-Za-z0-9._~%-]+", encoded_id)
            )
        if not fixed_route and not history_route:
            raise ValueError("transport route is not allowed")
        if method == "GET" and payload is not None:
            raise ValueError("GET payload is not allowed")

        body: bytearray | None = None
        if payload is not None:
            try:
                body = bytearray(
                    json.dumps(
                        dict(payload),
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
            except (TypeError, ValueError, UnicodeError):
                raise ComfyClientError(ComfyErrorCode.REJECTED) from None

        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(self._config.request_timeout_seconds):
                reader, writer = await asyncio.open_connection(
                    self._config.host,
                    self._config.port,
                    limit=self._config.max_header_bytes,
                )
                headers = [
                    f"{method} {path} HTTP/1.1",
                    f"Host: {self._config.host}:{self._config.port}",
                    "Accept: application/json",
                    "Connection: close",
                ]
                if body is not None:
                    headers.extend(
                        (
                            "Content-Type: application/json",
                            f"Content-Length: {len(body)}",
                        )
                    )
                request_head = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
                writer.write(request_head)
                if body is not None:
                    writer.write(body)
                await writer.drain()
                status, response_headers = await self._read_response_head(reader)
                response_body = await self._read_response_body(reader, response_headers)
        except TimeoutError:
            raise ComfyClientError(ComfyErrorCode.TIMEOUT) from None
        except ComfyClientError:
            raise
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            # IncompleteReadError retains its partial bytes.  Suppress the
            # original exception so error reporting cannot surface a partial
            # prompt or response body.
            raise ComfyClientError(ComfyErrorCode.UNAVAILABLE) from None
        finally:
            if body is not None:
                body[:] = b"\x00" * len(body)
                body.clear()
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass

        if not 200 <= status < 300:
            response_body[:] = b"\x00" * len(response_body)
            response_body.clear()
            raise ComfyClientError(ComfyErrorCode.REJECTED)
        if not response_body:
            return MappingProxyType({})
        try:
            decoded = json.loads(response_body)
        except (json.JSONDecodeError, UnicodeError):
            response_body[:] = b"\x00" * len(response_body)
            response_body.clear()
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE) from None
        response_body[:] = b"\x00" * len(response_body)
        response_body.clear()
        if not isinstance(decoded, dict):
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        return decoded

    async def websocket_messages(
        self,
        client_id: str,
    ) -> AsyncIterator[Mapping[str, Any]]:
        if self._closed:
            raise ComfyClientError(ComfyErrorCode.CONNECTION_CLOSED)
        if _CLIENT_ID.fullmatch(client_id) is None:
            raise ValueError("ComfyUI client_id is invalid")

        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(
                self._config.websocket_connect_timeout_seconds
            ):
                reader, writer = await asyncio.open_connection(
                    self._config.host,
                    self._config.port,
                    limit=self._config.max_header_bytes,
                )
                websocket_key = base64.b64encode(os.urandom(16)).decode("ascii")
                path = f"/ws?clientId={quote(client_id, safe='')}"
                request = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {self._config.host}:{self._config.port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {websocket_key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                writer.write(request)
                await writer.drain()
                status, headers = await self._read_response_head(reader)
                expected_accept = base64.b64encode(
                    hashlib.sha1(
                        (websocket_key + _WS_GUID).encode("ascii"),
                        usedforsecurity=False,
                    ).digest()
                ).decode("ascii")
                if (
                    status != 101
                    or "websocket" not in self._header_tokens(headers, "upgrade")
                    or "upgrade" not in self._header_tokens(headers, "connection")
                    or self._one_header(headers, "sec-websocket-accept")
                    != expected_accept
                ):
                    raise ComfyClientError(ComfyErrorCode.PROTOCOL)

            fragments = bytearray()
            fragment_opcode: int | None = None
            while True:
                async with asyncio.timeout(
                    self._config.websocket_message_timeout_seconds
                ):
                    fin, opcode, payload = await self._read_ws_frame(reader)
                if opcode == 0x8:
                    payload.clear()
                    return
                if opcode == 0x9:
                    await self._write_ws_frame(writer, opcode=0xA, payload=payload)
                    payload.clear()
                    continue
                if opcode == 0xA:
                    payload.clear()
                    continue
                if opcode == 0x2:
                    # Binary preview frames are not part of the private protocol.
                    if not fin:
                        payload.clear()
                        raise ComfyClientError(ComfyErrorCode.PROTOCOL)
                    payload.clear()
                    continue
                if opcode == 0x1:
                    if fragment_opcode is not None:
                        raise ComfyClientError(ComfyErrorCode.PROTOCOL)
                    if fin:
                        message_bytes = payload
                    else:
                        fragments.extend(payload)
                        payload.clear()
                        fragment_opcode = opcode
                        continue
                elif opcode == 0x0:
                    if fragment_opcode != 0x1:
                        payload.clear()
                        raise ComfyClientError(ComfyErrorCode.PROTOCOL)
                    fragments.extend(payload)
                    payload.clear()
                    if len(fragments) > self._config.max_websocket_message_bytes:
                        raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
                    if not fin:
                        continue
                    message_bytes = bytearray(fragments)
                    fragments.clear()
                    fragment_opcode = None
                else:
                    raise ComfyClientError(ComfyErrorCode.PROTOCOL)

                if len(message_bytes) > self._config.max_websocket_message_bytes:
                    raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
                try:
                    decoded = json.loads(message_bytes)
                except (json.JSONDecodeError, UnicodeError):
                    message_bytes[:] = b"\x00" * len(message_bytes)
                    message_bytes.clear()
                    raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE) from None
                message_bytes[:] = b"\x00" * len(message_bytes)
                message_bytes.clear()
                if not isinstance(decoded, dict):
                    raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
                yield decoded
        except TimeoutError:
            raise ComfyClientError(ComfyErrorCode.TIMEOUT) from None
        except ComfyClientError:
            raise
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise ComfyClientError(ComfyErrorCode.UNAVAILABLE) from None
        finally:
            if writer is not None:
                if not writer.is_closing():
                    try:
                        await self._write_ws_frame(writer, opcode=0x8, payload=b"")
                    except (OSError, ComfyClientError):
                        pass
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass

    async def aclose(self) -> None:
        self._closed = True

    async def _read_response_head(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[int, dict[str, list[str]]]:
        try:
            raw = await reader.readuntil(_HEADER_END)
        except asyncio.LimitOverrunError:
            raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE) from None
        if len(raw) > self._config.max_header_bytes:
            raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
        try:
            lines = raw[:-4].decode("iso-8859-1").split("\r\n")
            version, raw_status, _reason = lines[0].split(" ", 2)
            status = int(raw_status, 10)
        except (ValueError, UnicodeError, IndexError):
            raise ComfyClientError(ComfyErrorCode.PROTOCOL) from None
        if version not in {"HTTP/1.0", "HTTP/1.1"} or not 100 <= status <= 599:
            raise ComfyClientError(ComfyErrorCode.PROTOCOL)
        headers: dict[str, list[str]] = {}
        for line in lines[1:]:
            if not line or line[0].isspace() or ":" not in line:
                raise ComfyClientError(ComfyErrorCode.PROTOCOL)
            name, value = line.split(":", 1)
            normalised_name = name.strip().lower()
            if not normalised_name or any(char.isspace() for char in normalised_name):
                raise ComfyClientError(ComfyErrorCode.PROTOCOL)
            headers.setdefault(normalised_name, []).append(value.strip())
        return status, headers

    async def _read_response_body(
        self,
        reader: asyncio.StreamReader,
        headers: Mapping[str, list[str]],
    ) -> bytearray:
        transfer_encoding = self._one_header(headers, "transfer-encoding")
        if transfer_encoding is not None:
            if transfer_encoding.lower() != "chunked":
                raise ComfyClientError(ComfyErrorCode.PROTOCOL)
            return await self._read_chunked_body(reader)
        content_length = self._one_header(headers, "content-length")
        if content_length is not None:
            try:
                size = int(content_length, 10)
            except ValueError:
                raise ComfyClientError(ComfyErrorCode.PROTOCOL) from None
            if size < 0 or size > self._config.max_response_bytes:
                raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
            return bytearray(await reader.readexactly(size))
        buffer = bytearray()
        while True:
            chunk = await reader.read(64 * 1024)
            if not chunk:
                break
            if len(buffer) + len(chunk) > self._config.max_response_bytes:
                raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
            buffer.extend(chunk)
        return buffer

    async def _read_chunked_body(self, reader: asyncio.StreamReader) -> bytearray:
        body = bytearray()
        while True:
            line = await reader.readline()
            if not line.endswith(b"\r\n") or len(line) > 128:
                raise ComfyClientError(ComfyErrorCode.PROTOCOL)
            try:
                size = int(line[:-2].split(b";", 1)[0], 16)
            except ValueError:
                raise ComfyClientError(ComfyErrorCode.PROTOCOL) from None
            if size == 0:
                # Consume trailers up to the empty line without retaining them.
                trailer_size = 0
                while True:
                    trailer = await reader.readline()
                    trailer_size += len(trailer)
                    if trailer_size > self._config.max_header_bytes:
                        raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
                    if trailer == b"\r\n":
                        return body
                    if not trailer:
                        raise ComfyClientError(ComfyErrorCode.PROTOCOL)
            if len(body) + size > self._config.max_response_bytes:
                raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
            body.extend(await reader.readexactly(size))
            if await reader.readexactly(2) != b"\r\n":
                raise ComfyClientError(ComfyErrorCode.PROTOCOL)

    async def _read_ws_frame(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[bool, int, bytearray]:
        first, second = await reader.readexactly(2)
        fin = bool(first & 0x80)
        rsv = first & 0x70
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if rsv or masked:
            raise ComfyClientError(ComfyErrorCode.PROTOCOL)
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await reader.readexactly(8))[0]
        if length > self._config.max_websocket_message_bytes:
            raise ComfyClientError(ComfyErrorCode.RESPONSE_TOO_LARGE)
        if opcode >= 0x8 and (not fin or length > 125):
            raise ComfyClientError(ComfyErrorCode.PROTOCOL)
        return fin, opcode, bytearray(await reader.readexactly(length))

    @staticmethod
    async def _write_ws_frame(
        writer: asyncio.StreamWriter,
        *,
        opcode: int,
        payload: bytes | bytearray,
    ) -> None:
        if len(payload) > 125 and opcode >= 0x8:
            raise ComfyClientError(ComfyErrorCode.PROTOCOL)
        mask = os.urandom(4)
        length = len(payload)
        head = bytearray((0x80 | opcode,))
        if length < 126:
            head.append(0x80 | length)
        elif length <= 0xFFFF:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", length))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", length))
        head.extend(mask)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        writer.write(head)
        writer.write(masked)
        await writer.drain()

    @staticmethod
    def _one_header(headers: Mapping[str, list[str]], name: str) -> str | None:
        values = headers.get(name, [])
        if len(values) > 1:
            raise ComfyClientError(ComfyErrorCode.PROTOCOL)
        return values[0] if values else None

    @classmethod
    def _header_tokens(
        cls,
        headers: Mapping[str, list[str]],
        name: str,
    ) -> set[str]:
        value = cls._one_header(headers, name)
        if value is None:
            return set()
        return {token.strip().lower() for token in value.split(",") if token.strip()}


__all__ = [
    "ComfyClientConfig",
    "ComfyClientError",
    "ComfyErrorCode",
    "ComfyHistoryState",
    "ComfyQueueCounts",
    "ComfyProgressEvent",
    "ComfySystemStats",
    "ComfyTransport",
    "ComfyUIClient",
    "ProgressKind",
    "ProgressStage",
    "PromptSubmission",
    "map_progress_message",
]
