"""Final-MP4 result storage abstractions.

Only the encoded result crosses this boundary. Prompts, input assets, workflow
parameters, frames, latents and previews remain owned by the RAM/VRAM path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from app.core.config import ResultStorageMode
from app.core.memory_store import ReaderLease, ResultAccumulator, ResultBlob


class ResultStorageError(RuntimeError):
    """Content-free runtime failure in the final-result store."""


class ResultStorageFull(ResultStorageError):
    """The configured result quota or free-space reserve was exhausted."""


class ResultStorageConfigurationError(ResultStorageError):
    """The persistent result root failed a required safety invariant."""


@runtime_checkable
class ResultReader(Protocol):
    size: int
    sha256: str
    metadata: Mapping[str, Any]

    async def iter_chunks(self) -> AsyncIterator[memoryview]: ...

    def close(self) -> None: ...


@runtime_checkable
class ResultSink(Protocol):
    @property
    def size(self) -> int: ...


@runtime_checkable
class ResultResource(Protocol):
    size: int
    sha256: str
    metadata: Mapping[str, Any]

    def open_reader(
        self,
        *,
        touch: Callable[[], None] | None = None,
    ) -> ResultReader: ...

    def close_readers(self, reason: str = "result revoked") -> None: ...


class ResultStore(Protocol):
    mode: ResultStorageMode

    async def startup(self) -> None: ...

    async def create_sink(self, *, max_bytes: int) -> ResultSink: ...

    async def append(self, sink: ResultSink, data: bytes) -> None: ...

    async def seal(
        self,
        sink: ResultSink,
        *,
        metadata: Mapping[str, Any] | None = None,
        max_readers: int = 4,
    ) -> ResultResource: ...

    async def abort(self, sink: ResultSink) -> None: ...

    async def destroy(self, resource: ResultResource) -> None: ...

    async def close(self) -> None: ...


class MemoryResultStore:
    """Adapter preserving the existing best-effort-wiped RAM result path."""

    mode = ResultStorageMode.MEMORY

    async def startup(self) -> None:
        return None

    async def create_sink(self, *, max_bytes: int) -> ResultAccumulator:
        return ResultAccumulator(max_bytes=max_bytes)

    async def append(self, sink: ResultSink, data: bytes) -> None:
        assert isinstance(sink, ResultAccumulator)
        sink.append(data)

    async def seal(
        self,
        sink: ResultSink,
        *,
        metadata: Mapping[str, Any] | None = None,
        max_readers: int = 4,
    ) -> ResultBlob:
        assert isinstance(sink, ResultAccumulator)
        return sink.seal(metadata=metadata, max_readers=max_readers)

    async def abort(self, sink: ResultSink) -> None:
        assert isinstance(sink, ResultAccumulator)
        sink.abort()

    async def destroy(self, resource: ResultResource) -> None:
        assert isinstance(resource, ResultBlob)
        resource.close_readers("job content destroyed")
        resource.wipe(force=True)

    async def close(self) -> None:
        return None


__all__ = [
    "MemoryResultStore",
    "ResultReader",
    "ResultResource",
    "ResultSink",
    "ResultStorageConfigurationError",
    "ResultStorageError",
    "ResultStorageFull",
    "ResultStore",
]
