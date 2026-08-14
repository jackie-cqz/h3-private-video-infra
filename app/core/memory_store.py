"""Loop-affine, in-memory storage primitives.

The classes in this module deliberately have no FastAPI/Starlette dependency.
They are intended to be owned by a single asyncio event loop.  Mutating methods
that are not coroutines contain no ``await`` and are therefore atomic with
respect to other tasks on that loop.  A higher-level job lock is responsible
for serialising ownership transfers between these objects.

The erasure helpers are best-effort only.  They overwrite mutable Python
buffers before dropping references, but cannot promise physical DRAM erasure or
erase copies made by Python, the HTTP stack, a kernel, or a client.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID, uuid4


SHA256_HEX_LENGTH: Final = 64
DEFAULT_EVENT_BUFFER_BYTES: Final = 1024 * 1024
DEFAULT_MAX_EVENT_BYTES: Final = 64 * 1024
_ZERO_BLOCK: Final = bytes(64 * 1024)


class MemoryStoreError(RuntimeError):
    """Base class for deterministic in-memory storage failures."""


class BufferLimitExceeded(MemoryStoreError):
    """A buffer would exceed its declared or configured limit."""


class IntegrityMismatch(MemoryStoreError):
    """The received bytes do not match the declared size or digest."""


class ResourceClosed(MemoryStoreError):
    """The caller attempted to use a closed or cancelled resource."""


class ReaderLimitExceeded(MemoryStoreError):
    """A sealed result has reached its bounded active-reader limit."""


class StaleLease(MemoryStoreError):
    """An upload or reader lease no longer belongs to its resource."""


class EventTooLarge(MemoryStoreError):
    """One serialised event exceeds the configured per-event limit."""


class UnsafeEventPayload(MemoryStoreError):
    """An event payload contains a field that may carry user content."""


def normalise_sha256(value: str) -> str:
    """Validate and return a lower-case SHA-256 hexadecimal digest."""

    normalised = value.strip().lower()
    if len(normalised) != SHA256_HEX_LENGTH:
        raise ValueError("SHA-256 must contain exactly 64 hexadecimal characters")
    try:
        bytes.fromhex(normalised)
    except ValueError as exc:
        raise ValueError("SHA-256 contains non-hexadecimal characters") from exc
    return normalised


def wipe_bytearray(buffer: bytearray | None, *, clear: bool = True) -> None:
    """Best-effort overwrite of a mutable byte buffer.

    ``bytearray.clear`` can fail while an external ``memoryview`` is exported.
    In that case the bytes have still been overwritten and the owning object can
    drop its reference safely; the exported view controls final reclamation.
    """

    if buffer is None:
        return
    view = memoryview(buffer)
    try:
        offset = 0
        while offset < len(view):
            width = min(len(_ZERO_BLOCK), len(view) - offset)
            view[offset : offset + width] = _ZERO_BLOCK[:width]
            offset += width
    finally:
        view.release()
    if clear:
        try:
            buffer.clear()
        except BufferError:
            # An exported memoryview may temporarily prevent resizing.  The
            # contents are already zeroed; final reclamation happens later.
            pass


def wipe_buffers(buffers: Sequence[bytearray]) -> None:
    """Best-effort overwrite every buffer in ``buffers``."""

    for buffer in buffers:
        wipe_bytearray(buffer)


class AssetState(StrEnum):
    EMPTY = "EMPTY"
    RECEIVING = "RECEIVING"
    VERIFIED = "VERIFIED"
    CLOSED = "CLOSED"


class AssetUpload:
    """Request-local upload buffer with incremental SHA-256 verification.

    ``AssetSlot.begin_upload`` creates the lease while the job is locked.  The
    HTTP layer may then call ``append`` between request-stream awaits without
    holding the job lock.  It must call ``finish`` before handing the lease back
    to ``AssetSlot.commit`` under the job lock.
    """

    __slots__ = (
        "asset_id",
        "generation",
        "content_length",
        "expected_sha256",
        "cancel_event",
        "_buffer",
        "_hasher",
        "_finished",
        "_closed",
        "_digest",
    )

    def __init__(
        self,
        *,
        asset_id: str,
        generation: int,
        content_length: int,
        expected_sha256: str,
    ) -> None:
        self.asset_id = asset_id
        self.generation = generation
        self.content_length = content_length
        self.expected_sha256 = normalise_sha256(expected_sha256)
        self.cancel_event = asyncio.Event()
        self._buffer: bytearray | None = bytearray()
        self._hasher = hashlib.sha256()
        self._finished = False
        self._closed = False
        self._digest: str | None = None

    @property
    def size(self) -> int:
        return 0 if self._buffer is None else len(self._buffer)

    @property
    def digest(self) -> str | None:
        return self._digest

    @property
    def finished(self) -> bool:
        return self._finished and not self._closed

    @property
    def closed(self) -> bool:
        return self._closed

    def append(self, data: bytes | bytearray | memoryview) -> None:
        if self._closed or self.cancel_event.is_set() or self._buffer is None:
            raise ResourceClosed("asset upload is closed")
        if self._finished:
            raise ResourceClosed("asset upload has already been finalised")
        incoming = memoryview(data)
        try:
            next_size = len(self._buffer) + incoming.nbytes
            if next_size > self.content_length:
                self.cancel()
                raise BufferLimitExceeded("upload exceeded declared Content-Length")
            self._hasher.update(incoming)
            self._buffer.extend(incoming)
        finally:
            incoming.release()

    def finish(self) -> str:
        if self._closed or self.cancel_event.is_set() or self._buffer is None:
            raise ResourceClosed("asset upload is closed")
        if self._finished:
            assert self._digest is not None
            return self._digest
        if len(self._buffer) != self.content_length:
            self.cancel()
            raise IntegrityMismatch("upload size does not match Content-Length")
        digest = self._hasher.hexdigest()
        if digest != self.expected_sha256:
            self.cancel()
            raise IntegrityMismatch("upload SHA-256 does not match X-Content-SHA256")
        self._digest = digest
        self._finished = True
        return digest

    def take_buffer(self) -> bytearray:
        """Transfer the verified buffer to its slot without copying."""

        if not self.finished or self._buffer is None:
            raise ResourceClosed("asset upload is not ready for commit")
        buffer = self._buffer
        self._buffer = None
        self._closed = True
        return buffer

    def detach_for_cleanup(self) -> bytearray | None:
        """Invalidate the lease and transfer any partial buffer for erasure."""

        self.cancel_event.set()
        buffer = self._buffer
        self._buffer = None
        self._closed = True
        self._finished = False
        self._digest = None
        return buffer

    def cancel(self) -> None:
        """Cancel and immediately best-effort erase a partial upload."""

        buffer = self.detach_for_cleanup()
        wipe_bytearray(buffer)


@dataclass(frozen=True, slots=True)
class AssetSnapshot:
    asset_id: str
    state: AssetState
    size: int
    sha256: str | None
    generation: int


class AssetSlot:
    """One declared, job-scoped asset slot.

    Methods are synchronous and must be called while the owning job lock is
    held.  Generation checks prevent a cancelled/overwritten upload from being
    committed by a late request callback.
    """

    __slots__ = (
        "asset_id",
        "max_bytes",
        "state",
        "generation",
        "_upload",
        "_buffer",
        "_sha256",
    )

    def __init__(self, asset_id: str, *, max_bytes: int) -> None:
        if not asset_id:
            raise ValueError("asset_id must not be empty")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.asset_id = asset_id
        self.max_bytes = max_bytes
        self.state = AssetState.EMPTY
        self.generation = 0
        self._upload: AssetUpload | None = None
        self._buffer: bytearray | None = None
        self._sha256: str | None = None

    @property
    def verified(self) -> bool:
        return self.state is AssetState.VERIFIED and self._buffer is not None

    @property
    def receiving(self) -> bool:
        return self.state is AssetState.RECEIVING

    def snapshot(self) -> AssetSnapshot:
        return AssetSnapshot(
            asset_id=self.asset_id,
            state=self.state,
            size=0 if self._buffer is None else len(self._buffer),
            sha256=self._sha256,
            generation=self.generation,
        )

    def begin_upload(self, *, content_length: int, expected_sha256: str) -> AssetUpload:
        if self.state is AssetState.CLOSED:
            raise ResourceClosed("asset slot is closed")
        if content_length <= 0:
            raise ValueError("Content-Length must be positive")
        if content_length > self.max_bytes:
            raise BufferLimitExceeded("asset exceeds its configured limit")

        # Retrying a slot intentionally destroys the previous verified or
        # partial value before accepting the replacement.
        wipe_buffers(self.drain(close=False))
        self.generation += 1
        upload = AssetUpload(
            asset_id=self.asset_id,
            generation=self.generation,
            content_length=content_length,
            expected_sha256=expected_sha256,
        )
        self._upload = upload
        self.state = AssetState.RECEIVING
        return upload

    def commit(self, upload: AssetUpload) -> AssetSnapshot:
        if (
            self.state is not AssetState.RECEIVING
            or self._upload is not upload
            or upload.generation != self.generation
        ):
            upload.cancel()
            raise StaleLease("asset upload no longer owns this slot")
        buffer = upload.take_buffer()
        self._upload = None
        self._buffer = buffer
        self._sha256 = upload.digest
        self.state = AssetState.VERIFIED
        return self.snapshot()

    def abort(self, upload: AssetUpload) -> None:
        if self._upload is upload and upload.generation == self.generation:
            buffer = upload.detach_for_cleanup()
            self._upload = None
            self._buffer = None
            self._sha256 = None
            self.state = AssetState.EMPTY
            self.generation += 1
            wipe_bytearray(buffer)
        else:
            upload.cancel()

    def consume(self) -> bytearray:
        """Transfer verified bytes to a one-time worker-side consumer."""

        if not self.verified or self._buffer is None:
            raise ResourceClosed("asset is not verified")
        buffer = self._buffer
        self._buffer = None
        self._sha256 = None
        self.state = AssetState.CLOSED
        self.generation += 1
        return buffer

    def drain(self, *, close: bool = True) -> list[bytearray]:
        """Invalidate the slot and detach buffers for erasure by the caller."""

        buffers: list[bytearray] = []
        if self._upload is not None:
            partial = self._upload.detach_for_cleanup()
            if partial is not None:
                buffers.append(partial)
        if self._buffer is not None:
            buffers.append(self._buffer)
        self._upload = None
        self._buffer = None
        self._sha256 = None
        self.generation += 1
        self.state = AssetState.CLOSED if close else AssetState.EMPTY
        return buffers


class ResultAccumulator:
    """Chunked result builder with an incremental size and SHA-256."""

    __slots__ = ("max_bytes", "_chunks", "_size", "_hasher", "_closed")

    def __init__(self, *, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = max_bytes
        self._chunks: list[bytearray] = []
        self._size = 0
        self._hasher = hashlib.sha256()
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def closed(self) -> bool:
        return self._closed

    def append(self, data: bytes | bytearray | memoryview) -> None:
        if self._closed:
            raise ResourceClosed("result accumulator is closed")
        view = memoryview(data)
        try:
            next_size = self._size + view.nbytes
            if next_size > self.max_bytes:
                self.abort()
                raise BufferLimitExceeded("result exceeds its configured limit")
            chunk = bytearray(view)
            self._chunks.append(chunk)
            self._hasher.update(view)
            self._size = next_size
        finally:
            view.release()

    def seal(
        self,
        *,
        metadata: Mapping[str, Any] | None = None,
        max_readers: int = 4,
    ) -> ResultBlob:
        if self._closed:
            raise ResourceClosed("result accumulator is closed")
        if not self._chunks:
            raise IntegrityMismatch("empty result cannot become READY")
        chunks = self._chunks
        self._chunks = []
        self._closed = True
        return ResultBlob(
            chunks=chunks,
            size=self._size,
            sha256=self._hasher.hexdigest(),
            metadata=metadata,
            max_readers=max_readers,
        )

    def drain(self) -> list[bytearray]:
        chunks = self._chunks
        self._chunks = []
        self._size = 0
        self._closed = True
        return chunks

    def abort(self) -> None:
        wipe_buffers(self.drain())


class ReaderCancelled(ResourceClosed):
    """A result stream was revoked by ACK, DELETE, TTL, or shutdown."""


class ResultBlob:
    """Sealed chunk collection with revocable, reference-counted readers."""

    __slots__ = (
        "size",
        "sha256",
        "metadata",
        "_chunks",
        "_accept_readers",
        "_max_readers",
        "_leases",
        "_readers_zero",
        "_wiped",
    )

    def __init__(
        self,
        *,
        chunks: list[bytearray],
        size: int,
        sha256: str,
        metadata: Mapping[str, Any] | None = None,
        max_readers: int = 4,
    ) -> None:
        if max_readers < 1:
            raise ValueError("max_readers must be positive")
        self.size = size
        self.sha256 = normalise_sha256(sha256)
        self.metadata = MappingProxyType(dict(metadata or {}))
        self._chunks = chunks
        self._accept_readers = True
        self._max_readers = max_readers
        self._leases: dict[UUID, ReaderLease] = {}
        self._readers_zero = asyncio.Event()
        self._readers_zero.set()
        self._wiped = False

    @property
    def reader_count(self) -> int:
        return len(self._leases)

    @property
    def accepting_readers(self) -> bool:
        return self._accept_readers and not self._wiped

    @property
    def wiped(self) -> bool:
        return self._wiped

    def open_reader(self, *, touch: Callable[[], None] | None = None) -> ReaderLease:
        if not self.accepting_readers:
            raise ResourceClosed("result no longer accepts readers")
        if len(self._leases) >= self._max_readers:
            raise ReaderLimitExceeded("result reader limit reached")
        lease = ReaderLease(blob=self, lease_id=uuid4(), touch=touch)
        self._leases[lease.lease_id] = lease
        self._readers_zero.clear()
        return lease

    def close_readers(self, reason: str = "result revoked") -> None:
        self._accept_readers = False
        for lease in tuple(self._leases.values()):
            lease._cancel(reason)
        if not self._leases:
            self._readers_zero.set()

    async def wait_readers_zero(self, timeout: float | None = None) -> bool:
        if not self._leases:
            return True
        try:
            if timeout is None:
                await self._readers_zero.wait()
            else:
                await asyncio.wait_for(self._readers_zero.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def force_release_readers(self, reason: str = "reader grace period elapsed") -> None:
        self._accept_readers = False
        for lease in tuple(self._leases.values()):
            lease._force_close(reason)
        self._leases.clear()
        self._readers_zero.set()

    def wipe(self, *, force: bool = False) -> bool:
        """Overwrite all chunks once no readers remain.

        Returns ``False`` without changing the blob when readers still exist and
        ``force`` is false.
        """

        if self._wiped:
            return True
        self._accept_readers = False
        if self._leases and not force:
            return False
        if force:
            self.force_release_readers()
        chunks = self._chunks
        self._chunks = []
        wipe_buffers(chunks)
        self._wiped = True
        return True

    def _release(self, lease: ReaderLease) -> None:
        current = self._leases.get(lease.lease_id)
        if current is lease:
            self._leases.pop(lease.lease_id, None)
        if not self._leases:
            self._readers_zero.set()


class ReaderLease:
    """Revocable lease for one from-the-start result download.

    Use it as an async context manager.  ``iter_chunks`` yields read-only
    memoryviews and closes the lease in ``finally``.  The consumer must not hold
    a yielded view after asking for the next chunk.
    """

    __slots__ = (
        "lease_id",
        "_blob",
        "_touch",
        "_cancel_event",
        "_cancel_reason",
        "_closed",
    )

    def __init__(
        self,
        *,
        blob: ResultBlob,
        lease_id: UUID,
        touch: Callable[[], None] | None,
    ) -> None:
        self.lease_id = lease_id
        self._blob = blob
        self._touch = touch
        self._cancel_event = asyncio.Event()
        self._cancel_reason = "result reader closed"
        self._closed = False

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def size(self) -> int:
        return self._blob.size

    @property
    def sha256(self) -> str:
        return self._blob.sha256

    @property
    def metadata(self) -> Mapping[str, Any]:
        return self._blob.metadata

    def _check_open(self) -> None:
        if self._closed or self._cancel_event.is_set():
            raise ReaderCancelled(self._cancel_reason)

    async def iter_chunks(self) -> AsyncIterator[memoryview]:
        try:
            for chunk in self._blob._chunks:
                self._check_open()
                if self._touch is not None:
                    self._touch()
                yield memoryview(chunk).toreadonly()
                self._check_open()
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._blob._release(self)

    def _cancel(self, reason: str) -> None:
        if not self._closed:
            self._cancel_reason = reason
            self._cancel_event.set()

    def _force_close(self, reason: str) -> None:
        self._cancel_reason = reason
        self._cancel_event.set()
        self._closed = True

    async def __aenter__(self) -> ReaderLease:
        self._check_open()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class SafeEvent:
    event_id: int
    event_type: str
    payload_json: bytes
    sse_bytes: bytes

    @property
    def charged_bytes(self) -> int:
        return len(self.sse_bytes)


@dataclass(frozen=True, slots=True)
class EventBatch:
    events: tuple[SafeEvent, ...]
    next_cursor: int
    reset_required: bool
    closed: bool
    timed_out: bool = False


class EventHub:
    """A byte-bounded event replay ring with non-buffered heartbeats.

    The hub stores only pre-serialised, schema-safe events.  It wakes waiters by
    replacing one-shot futures, so one subscriber cannot clear another
    subscriber's notification.
    """

    DEFAULT_EVENT_TYPES: Final = frozenset(
        {"state", "queue", "progress", "ready", "error", "purged"}
    )
    FORBIDDEN_KEYS: Final = frozenset(
        {
            "prompt",
            "input",
            "input_bytes",
            "asset_bytes",
            "filename",
            "file_name",
            "path",
            "workflow",
            "traceback",
        }
    )

    __slots__ = (
        "max_bytes",
        "max_event_bytes",
        "allowed_event_types",
        "_events",
        "_bytes",
        "_last_id",
        "_version",
        "_closed",
        "_waiters",
    )

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_EVENT_BUFFER_BYTES,
        max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
        allowed_event_types: frozenset[str] | None = None,
    ) -> None:
        if max_bytes <= 0 or max_event_bytes <= 0:
            raise ValueError("event buffer limits must be positive")
        if max_event_bytes > max_bytes:
            raise ValueError("max_event_bytes cannot exceed max_bytes")
        self.max_bytes = max_bytes
        self.max_event_bytes = max_event_bytes
        self.allowed_event_types = allowed_event_types or self.DEFAULT_EVENT_TYPES
        self._events: deque[SafeEvent] = deque()
        self._bytes = 0
        self._last_id = 0
        self._version = 0
        self._closed = False
        self._waiters: set[asyncio.Future[None]] = set()

    @property
    def buffered_bytes(self) -> int:
        return self._bytes

    @property
    def last_event_id(self) -> int:
        return self._last_id

    @property
    def closed(self) -> bool:
        return self._closed

    @classmethod
    def _validate_payload(cls, value: Any, *, path: str = "payload") -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise UnsafeEventPayload(f"{path} contains a non-string key")
                if key.lower() in cls.FORBIDDEN_KEYS:
                    raise UnsafeEventPayload(f"{path}.{key} is forbidden in SSE events")
                cls._validate_payload(child, path=f"{path}.{key}")
            return
        if isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                cls._validate_payload(child, path=f"{path}[{index}]")
            return
        if value is None or isinstance(value, (str, int, float, bool)):
            return
        raise UnsafeEventPayload(f"{path} contains a non-JSON scalar")

    def publish(self, event_type: str, payload: Mapping[str, Any]) -> SafeEvent:
        if self._closed:
            raise ResourceClosed("event hub is closed")
        if event_type not in self.allowed_event_types:
            raise ValueError(f"unsupported event type: {event_type}")
        self._validate_payload(payload)
        payload_json = json.dumps(
            dict(payload),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        event_id = self._last_id + 1
        sse_bytes = (
            f"id: {event_id}\nevent: {event_type}\ndata: ".encode("ascii")
            + payload_json
            + b"\n\n"
        )
        if len(sse_bytes) > self.max_event_bytes:
            raise EventTooLarge("serialised event exceeds max_event_bytes")
        event = SafeEvent(event_id, event_type, payload_json, sse_bytes)
        self._last_id = event_id
        self._events.append(event)
        self._bytes += event.charged_bytes
        while self._bytes > self.max_bytes and self._events:
            removed = self._events.popleft()
            self._bytes -= removed.charged_bytes
        self._notify_waiters()
        return event

    def snapshot(self, after_event_id: int = 0, *, limit: int = 128) -> EventBatch:
        if after_event_id < 0:
            raise ValueError("after_event_id must be non-negative")
        if limit <= 0:
            raise ValueError("limit must be positive")
        oldest = self._events[0].event_id if self._events else self._last_id + 1
        reset_required = after_event_id < oldest - 1 or after_event_id > self._last_id
        if after_event_id > self._last_id:
            after_event_id = self._last_id
        events = tuple(
            event for event in self._events if event.event_id > after_event_id
        )[:limit]
        next_cursor = events[-1].event_id if events else max(after_event_id, self._last_id)
        return EventBatch(
            events=events,
            next_cursor=next_cursor,
            reset_required=reset_required,
            closed=self._closed,
        )

    def subscribe(self, *, after_event_id: int = 0) -> EventSubscription:
        return EventSubscription(self, after_event_id=after_event_id)

    def clear(self) -> None:
        self._events.clear()
        self._bytes = 0
        self._notify_waiters()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._notify_waiters()

    async def wait_for_change(self, version: int, timeout: float | None) -> bool:
        if self._closed or version != self._version:
            return True
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._waiters.add(waiter)
        # No await occurred between the version check and registration.  The
        # second check documents and protects future refactors.
        if self._closed or version != self._version:
            if not waiter.done():
                waiter.set_result(None)
        try:
            if timeout is None:
                await waiter
            else:
                await asyncio.wait_for(asyncio.shield(waiter), timeout)
            return True
        except TimeoutError:
            return False
        finally:
            self._waiters.discard(waiter)
            if not waiter.done():
                waiter.cancel()

    def _notify_waiters(self) -> None:
        self._version += 1
        for waiter in tuple(self._waiters):
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()


class EventSubscription:
    __slots__ = ("_hub", "cursor", "_closed")

    def __init__(self, hub: EventHub, *, after_event_id: int) -> None:
        if after_event_id < 0:
            raise ValueError("after_event_id must be non-negative")
        self._hub = hub
        self.cursor = after_event_id
        self._closed = False

    async def next_batch(
        self,
        *,
        timeout: float | None = None,
        limit: int = 128,
    ) -> EventBatch:
        if self._closed:
            raise ResourceClosed("event subscription is closed")
        while True:
            batch = self._hub.snapshot(self.cursor, limit=limit)
            if batch.events or batch.closed or batch.reset_required:
                self.cursor = batch.next_cursor
                return batch
            version = self._hub._version
            changed = await self._hub.wait_for_change(version, timeout)
            if not changed:
                return EventBatch(
                    events=(),
                    next_cursor=self.cursor,
                    reset_required=False,
                    closed=self._hub.closed,
                    timed_out=True,
                )

    def close(self) -> None:
        self._closed = True

    async def __aenter__(self) -> EventSubscription:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()
