"""Hardened disk-backed cache for final encoded MP4 results only.

The directory is deployment-owned and never exposed through the API. Files
use random names unrelated to jobs or users. This store is intentionally not a
durable job database: ACK, TTL, DELETE, graceful shutdown, and the next startup
all remove managed results.

All potentially blocking filesystem work is serialized on a small, dedicated
executor. Once an operation has entered that executor, task cancellation waits
for it to settle before cancellation is propagated. This keeps the in-memory
lifecycle state consistent with the filesystem state.
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import fcntl
import hashlib
import os
import re
import secrets
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from types import MappingProxyType
from typing import Any, Final, TypeVar, cast
from uuid import UUID, uuid4

from app.core.config import ResultStorageMode
from app.core.memory_store import (
    BufferLimitExceeded,
    ReaderCancelled,
    ReaderLimitExceeded,
    ResourceClosed,
)
from app.core.result_store import (
    ResultReader,
    ResultResource,
    ResultSink,
    ResultStorageConfigurationError,
    ResultStorageError,
    ResultStorageFull,
)


_MANAGED_NAME: Final[re.Pattern[str]] = re.compile(
    r"(?:\.h3-result-[0-9a-f]{32}\.part|h3-result-[0-9a-f]{32}\.mp4)"
)
_READ_CHUNK_BYTES: Final[int] = 1024 * 1024
_RENAME_NOREPLACE: Final[int] = 1
_T = TypeVar("_T")


def _storage_error() -> ResultStorageError:
    return ResultStorageError("final result storage failed")


def _close_fd(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _pread(fd: int, size: int, offset: int) -> bytes:
    """Read without allowing OS/path-bearing errors across the store boundary."""

    try:
        return os.pread(fd, size, offset)
    except OSError:
        raise _storage_error() from None


def _load_renameat2() -> Any | None:
    """Return libc renameat2 when available (Linux), without importing paths."""

    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError):
        return None
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    return function


_LIBC_RENAMEAT2: Final[Any | None] = _load_renameat2()


def _rename_noreplace(
    source: str,
    target: str,
    *,
    source_dir_fd: int,
    target_dir_fd: int,
) -> None:
    """Atomically publish ``source`` without ever replacing ``target``."""

    if _LIBC_RENAMEAT2 is not None:
        result = _LIBC_RENAMEAT2(
            source_dir_fd,
            os.fsencode(source),
            target_dir_fd,
            os.fsencode(target),
            _RENAME_NOREPLACE,
        )
        if result == 0:
            return
        error_number = ctypes.get_errno()
        if error_number not in {errno.ENOSYS, errno.EINVAL}:
            raise OSError(error_number, os.strerror(error_number))
    # The supported target is Linux. A link/unlink emulation can leave two
    # independently cleanup-sensitive names when either unlink fails, so fail
    # closed instead of creating an untracked final alias.
    raise OSError(errno.ENOTSUP, "atomic no-replace publication unavailable")


class _IOCancelled(BaseException):
    """An executor operation settled after its awaiting task was cancelled."""

    def __init__(
        self,
        cancellation: asyncio.CancelledError,
        *,
        result: object | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.cancellation = cancellation
        self.result = result
        self.error = error


class PersistentResultSink:
    __slots__ = (
        "max_bytes",
        "_dir_fd",
        "_fd",
        "_name",
        "_final_name",
        "_size",
        "_hasher",
        "_published",
        "_unlinked",
        "_closed",
    )

    def __init__(
        self,
        *,
        max_bytes: int,
        dir_fd: int,
        fd: int,
        part_name: str,
        final_name: str,
    ) -> None:
        self.max_bytes = max_bytes
        self._dir_fd = dir_fd
        self._fd = fd
        self._name = part_name
        self._final_name = final_name
        self._size = 0
        self._hasher = hashlib.sha256()
        self._published = False
        self._unlinked = False
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    def append_sync(self, data: bytes, min_free_bytes: int) -> None:
        if self._closed or self._fd < 0 or self._published or self._unlinked:
            raise ResourceClosed("result sink is closed")
        if self._size + len(data) > self.max_bytes:
            raise BufferLimitExceeded("result exceeds its configured limit")
        try:
            filesystem = os.statvfs(self._dir_fd)
        except OSError:
            raise _storage_error() from None
        if (
            filesystem.f_bavail * filesystem.f_frsize - len(data)
            < min_free_bytes
        ):
            raise ResultStorageFull("persistent result free-space reserve reached")

        view = memoryview(data)
        written_total = 0
        try:
            while written_total < view.nbytes:
                try:
                    written = os.write(self._fd, view[written_total:])
                except OSError:
                    raise _storage_error() from None
                if written <= 0:
                    raise _storage_error()
                piece = view[written_total : written_total + written]
                self._hasher.update(piece)
                self._size += written
                written_total += written
        finally:
            view.release()

    def publish_sync(self) -> os.stat_result:
        """Flush and publish the final name; safe to retry after fsync failure."""

        if self._closed or self._fd < 0 or self._unlinked:
            raise ResourceClosed("result sink is closed")
        if self._size <= 0:
            raise ResultStorageError("empty result cannot become ready")
        try:
            os.fdatasync(self._fd)
            if not self._published:
                _rename_noreplace(
                    self._name,
                    self._final_name,
                    source_dir_fd=self._dir_fd,
                    target_dir_fd=self._dir_fd,
                )
                self._name = self._final_name
                self._published = True
            os.fsync(self._dir_fd)
            identity = os.fstat(self._fd)
        except OSError:
            raise _storage_error() from None
        if (
            not stat.S_ISREG(identity.st_mode)
            or stat.S_IMODE(identity.st_mode) != 0o600
            or identity.st_uid != os.geteuid()
            or identity.st_nlink != 1
            or identity.st_size != self._size
        ):
            raise _storage_error()
        return identity

    def finish_seal(
        self,
        *,
        identity: os.stat_result,
        metadata: Mapping[str, Any] | None,
        max_readers: int,
        run_io: Callable[..., Awaitable[Any]],
    ) -> "PersistentResultResource":
        if self._closed or not self._published or self._fd < 0:
            raise ResourceClosed("result sink is closed")
        resource = PersistentResultResource(
            dir_fd=self._dir_fd,
            fd=self._fd,
            name=self._name,
            size=self._size,
            sha256=self._hasher.hexdigest(),
            metadata=metadata,
            max_readers=max_readers,
            identity=identity,
            run_io=run_io,
        )
        self._fd = -1
        self._closed = True
        return resource

    def abort_sync(self) -> None:
        """Remove a partial/published sink, with retryable directory durability."""

        if self._closed:
            return
        if not self._unlinked:
            try:
                os.unlink(self._name, dir_fd=self._dir_fd)
            except FileNotFoundError:
                pass
            except OSError:
                raise _storage_error() from None
            self._unlinked = True
        try:
            os.fsync(self._dir_fd)
        except OSError:
            raise _storage_error() from None
        fd = self._fd
        self._fd = -1
        self._closed = True
        _close_fd(fd)


class PersistentResultResource:
    __slots__ = (
        "size",
        "sha256",
        "metadata",
        "_dir_fd",
        "_fd",
        "_name",
        "_device",
        "_inode",
        "_max_readers",
        "_revoked",
        "_delete_pending",
        "_linked",
        "_deletion_synced",
        "_leases",
        "_destroyed",
        "_run_io",
    )

    def __init__(
        self,
        *,
        dir_fd: int,
        fd: int,
        name: str,
        size: int,
        sha256: str,
        metadata: Mapping[str, Any] | None,
        max_readers: int,
        identity: os.stat_result,
        run_io: Callable[..., Awaitable[Any]],
    ) -> None:
        if max_readers < 1:
            raise ValueError("max_readers must be positive")
        if (
            not stat.S_ISREG(identity.st_mode)
            or stat.S_IMODE(identity.st_mode) != 0o600
            or identity.st_uid != os.geteuid()
            or identity.st_nlink != 1
            or identity.st_size != size
        ):
            raise _storage_error()
        self.size = size
        self.sha256 = sha256
        self.metadata = MappingProxyType(dict(metadata or {}))
        self._dir_fd = dir_fd
        self._fd = fd
        self._name = name
        self._device = identity.st_dev
        self._inode = identity.st_ino
        self._max_readers = max_readers
        self._revoked = False
        self._delete_pending = False
        self._linked = True
        self._deletion_synced = False
        self._leases: dict[UUID, PersistentResultReader] = {}
        self._destroyed = False
        self._run_io = run_io

    def open_reader(
        self,
        *,
        touch: Callable[[], None] | None = None,
    ) -> "PersistentResultReader":
        # Opening the backing fd is deliberately lazy so the synchronous
        # protocol method performs no potentially blocking filesystem I/O.
        if self._revoked or self._delete_pending or self._destroyed:
            raise ResourceClosed("result no longer accepts readers")
        if len(self._leases) >= self._max_readers:
            raise ReaderLimitExceeded("result reader limit reached")
        reader = PersistentResultReader(
            resource=self,
            lease_id=uuid4(),
            touch=touch,
            run_io=self._run_io,
        )
        self._leases[reader.lease_id] = reader
        return reader

    def close_readers(self, reason: str = "result revoked") -> None:
        self._revoked = True
        for reader in tuple(self._leases.values()):
            reader._cancel(reason)

    def begin_destroy(self) -> bool:
        if self._destroyed:
            return False
        if self._delete_pending:
            raise ResourceClosed("result destruction is already in progress")
        self._delete_pending = True
        return True

    def cancel_destroy(self) -> None:
        self._delete_pending = False

    def delete_sync(self) -> None:
        """Unlink then fsync; a failed fsync can be retried while fd stays live."""

        if self._destroyed:
            return
        if not self._linked:
            try:
                os.fsync(self._dir_fd)
            except OSError:
                raise _storage_error() from None
            self._deletion_synced = True
            return
        try:
            os.unlink(self._name, dir_fd=self._dir_fd)
        except FileNotFoundError:
            pass
        except OSError:
            raise _storage_error() from None
        self._linked = False
        try:
            os.fsync(self._dir_fd)
        except OSError:
            raise _storage_error() from None
        self._deletion_synced = True

    async def finish_destroy(self, reason: str) -> None:
        if self._destroyed:
            return
        if not self._deletion_synced:
            raise _storage_error()
        self._revoked = True
        self._delete_pending = False
        self._destroyed = True
        readers = tuple(self._leases.values())
        for reader in readers:
            reader._cancel(reason)
            reader.close()
        if readers:
            await asyncio.gather(*(reader.aclose() for reader in readers))
        fd = self._fd
        self._fd = -1
        if fd >= 0:
            try:
                await self._run_io(_close_fd, fd)
            except _IOCancelled as cancelled:
                raise cancelled.cancellation

    def duplicate_fd_sync(self) -> int:
        """Duplicate and validate the retained resource fd without leak paths."""

        if self._destroyed or self._fd < 0:
            raise ResourceClosed("result is destroyed")
        try:
            fd = os.dup(self._fd)
        except OSError:
            raise _storage_error() from None
        try:
            os.set_inheritable(fd, False)
            identity = os.fstat(fd)
            expected_links = 1 if self._linked else 0
            if (
                not stat.S_ISREG(identity.st_mode)
                or stat.S_IMODE(identity.st_mode) != 0o600
                or identity.st_uid != os.geteuid()
                or identity.st_nlink != expected_links
                or identity.st_dev != self._device
                or identity.st_ino != self._inode
                or identity.st_size != self.size
            ):
                raise _storage_error()
            return fd
        except ResultStorageError:
            _close_fd(fd)
            raise
        except OSError:
            _close_fd(fd)
            raise _storage_error() from None

    def _release(self, reader: "PersistentResultReader") -> None:
        if self._leases.get(reader.lease_id) is reader:
            self._leases.pop(reader.lease_id, None)


class PersistentResultReader:
    __slots__ = (
        "lease_id",
        "size",
        "sha256",
        "metadata",
        "_resource",
        "_fd",
        "_offset",
        "_touch",
        "_cancelled",
        "_cancel_reason",
        "_closed",
        "_released",
        "_iterating",
        "_io_lock",
        "_close_task",
        "_run_io",
    )

    def __init__(
        self,
        *,
        resource: PersistentResultResource,
        lease_id: UUID,
        touch: Callable[[], None] | None,
        run_io: Callable[..., Awaitable[Any]],
    ) -> None:
        self.lease_id = lease_id
        self.size = resource.size
        self.sha256 = resource.sha256
        self.metadata = resource.metadata
        self._resource = resource
        self._fd = -1
        self._offset = 0
        self._touch = touch
        self._cancelled = False
        self._cancel_reason = "result reader closed"
        self._closed = False
        self._released = False
        self._iterating = False
        self._io_lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self._run_io = run_io

    def _check_open(self) -> None:
        if self._closed or self._cancelled:
            raise ReaderCancelled(self._cancel_reason)

    async def _read(self) -> bytes:
        async with self._io_lock:
            self._check_open()
            if self._fd < 0:
                try:
                    self._fd = cast(
                        int,
                        await self._run_io(self._resource.duplicate_fd_sync),
                    )
                except _IOCancelled as cancelled:
                    # The duplicate may have completed after cancellation.
                    # Attach it to this reader so iter_chunks' finally path
                    # closes it; never leave the settled fd unowned.
                    if isinstance(cancelled.result, int):
                        self._fd = cancelled.result
                    raise cancelled.cancellation
            self._check_open()
            try:
                chunk = cast(
                    bytes,
                    await self._run_io(
                        _pread,
                        self._fd,
                        _READ_CHUNK_BYTES,
                        self._offset,
                    ),
                )
            except _IOCancelled as cancelled:
                raise cancelled.cancellation
            self._check_open()
            self._offset += len(chunk)
            return chunk

    async def iter_chunks(self) -> AsyncIterator[memoryview]:
        if self._iterating:
            raise ResourceClosed("result reader is already being consumed")
        self._iterating = True
        try:
            while True:
                chunk = await self._read()
                if not chunk:
                    break
                if self._touch is not None:
                    self._touch()
                yield memoryview(chunk).toreadonly()
                self._check_open()
        finally:
            await self.aclose()

    async def _aclose_impl(self) -> None:
        try:
            async with self._io_lock:
                fd = self._fd
                self._fd = -1
                if fd >= 0:
                    try:
                        await self._run_io(_close_fd, fd)
                    except _IOCancelled as cancelled:
                        raise cancelled.cancellation
        finally:
            if not self._released:
                self._released = True
                self._resource._release(self)

    def close(self) -> None:
        if self._closed and self._close_task is not None:
            return
        self._closed = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            fd = self._fd
            self._fd = -1
            _close_fd(fd)
            if not self._released:
                self._released = True
                self._resource._release(self)
            return
        if self._close_task is None:
            self._close_task = loop.create_task(self._aclose_impl())

    async def aclose(self) -> None:
        self.close()
        assert self._close_task is not None
        task = self._close_task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancellation:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            # Observe any close error, but cancellation remains authoritative.
            try:
                task.result()
            except BaseException:
                pass
            raise cancellation

    def _cancel(self, reason: str) -> None:
        if not self._closed:
            self._cancel_reason = reason
            self._cancelled = True


class PersistentResultStore:
    """Exclusive, quota-bounded persistent cache for final MP4 bytes."""

    mode = ResultStorageMode.PERSISTENT

    def __init__(
        self,
        directory: os.PathLike[str] | str,
        *,
        quota_bytes: int,
        min_free_bytes: int,
    ) -> None:
        if quota_bytes <= 0 or min_free_bytes < 0:
            raise ValueError("persistent result limits are invalid")
        self._directory = os.fspath(directory)
        self._quota_bytes = quota_bytes
        self._min_free_bytes = min_free_bytes
        self._dir_fd = -1
        self._lock = asyncio.Lock()
        self._io_slots = asyncio.Semaphore(2)
        self._executor: ThreadPoolExecutor | None = None
        self._accounted: dict[object, int] = {}
        self._started = False

    def _ensure_executor(self) -> None:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="h3-result-io",
            )

    def _shutdown_executor(self) -> None:
        executor = self._executor
        self._executor = None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=False)

    async def _run_io(
        self,
        function: Callable[..., _T],
        *args: object,
    ) -> _T:
        executor = self._executor
        if executor is None:
            raise ResultStorageError("persistent result store is not started")
        await self._io_slots.acquire()
        try:
            # Do not rely on the loop's default-executor wakeup fd here. Some
            # hardened runtimes do not deliver that cross-thread notification
            # after filesystem syscalls. Polling the dedicated future keeps the
            # event loop responsive and retains bounded executor semantics.
            future = executor.submit(partial(function, *args))

            async def wait_for_result() -> _T:
                while not future.done():
                    await asyncio.sleep(0.001)
                return future.result()

            waiter = asyncio.create_task(wait_for_result())
            try:
                return await asyncio.shield(waiter)
            except asyncio.CancelledError as cancellation:
                while not waiter.done():
                    try:
                        await asyncio.shield(waiter)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if waiter.cancelled():
                    raise _IOCancelled(cancellation)
                try:
                    result = waiter.result()
                except BaseException as error:
                    raise _IOCancelled(cancellation, error=error) from None
                raise _IOCancelled(cancellation, result=result) from None
        finally:
            self._io_slots.release()

    async def startup(self) -> None:
        async with self._lock:
            if self._started:
                return
            self._ensure_executor()
            try:
                dir_fd = await self._run_io(self._startup_sync)
            except _IOCancelled as cancelled:
                if isinstance(cancelled.result, int):
                    _close_fd(cancelled.result)
                self._shutdown_executor()
                raise cancelled.cancellation
            except BaseException:
                self._shutdown_executor()
                raise
            self._dir_fd = dir_fd
            self._started = True

    def _startup_sync(self) -> int:
        path = os.path.abspath(self._directory)
        if not os.path.isabs(self._directory) or path == os.path.sep:
            raise ResultStorageConfigurationError(
                "persistent result directory is invalid"
            )
        try:
            resolved = os.path.realpath(path, strict=True)
        except OSError:
            raise ResultStorageConfigurationError(
                "persistent result directory is invalid"
            ) from None
        if resolved != path:
            raise ResultStorageConfigurationError(
                "persistent result directory is invalid"
            )
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            dir_fd = os.open(path, flags)
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            identity = os.fstat(dir_fd)
        except OSError:
            try:
                os.close(dir_fd)
            except (OSError, UnboundLocalError):
                pass
            raise ResultStorageConfigurationError(
                "persistent result directory is invalid"
            ) from None
        mode = stat.S_IMODE(identity.st_mode)
        if (
            not stat.S_ISDIR(identity.st_mode)
            or identity.st_uid != os.geteuid()
            or mode != 0o700
        ):
            os.close(dir_fd)
            raise ResultStorageConfigurationError(
                "persistent result directory is invalid"
            )
        try:
            filesystem = os.statvfs(dir_fd)
            available = filesystem.f_bavail * filesystem.f_frsize
            if available < self._min_free_bytes:
                raise ResultStorageConfigurationError(
                    "persistent result directory has insufficient free space"
                )

            # Complete the inventory and validate every entry before deleting
            # even one managed orphan.
            managed: list[str] = []
            for name in os.listdir(dir_fd):
                if _MANAGED_NAME.fullmatch(name) is None:
                    raise ResultStorageConfigurationError(
                        "persistent result directory contains unmanaged entries"
                    )
                item = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(item.st_mode)
                    or stat.S_IMODE(item.st_mode) != 0o600
                    or item.st_uid != os.geteuid()
                    or item.st_nlink != 1
                ):
                    raise ResultStorageConfigurationError(
                        "persistent result directory contains unsafe entries"
                    )
                managed.append(name)
            for name in managed:
                os.unlink(name, dir_fd=dir_fd)
            os.fsync(dir_fd)
        except ResultStorageConfigurationError:
            os.close(dir_fd)
            raise
        except OSError:
            os.close(dir_fd)
            raise ResultStorageConfigurationError(
                "persistent result directory cleanup failed"
            ) from None
        return dir_fd

    def _require_started(self) -> None:
        if not self._started or self._dir_fd < 0:
            raise ResultStorageError("persistent result store is not started")

    async def create_sink(self, *, max_bytes: int) -> PersistentResultSink:
        self._require_started()
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        async with self._lock:
            try:
                sink = await self._run_io(self._create_sink_sync, max_bytes)
            except _IOCancelled as cancelled:
                if isinstance(cancelled.result, PersistentResultSink):
                    orphan = cancelled.result
                    self._accounted[orphan] = orphan.size
                    try:
                        await self._run_io(orphan.abort_sync)
                    except BaseException:
                        # Keep ownership if compensation failed; close() can
                        # retry and no fd/file becomes detached from accounting.
                        if orphan._closed:
                            self._accounted.pop(orphan, None)
                    else:
                        self._accounted.pop(orphan, None)
                raise cancelled.cancellation
            self._accounted[sink] = 0
            return sink

    def _create_sink_sync(self, max_bytes: int) -> PersistentResultSink:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        for _attempt in range(8):
            token = secrets.token_hex(16)
            part_name = f".h3-result-{token}.part"
            final_name = f"h3-result-{token}.mp4"
            try:
                fd = os.open(part_name, flags, 0o600, dir_fd=self._dir_fd)
            except FileExistsError:
                continue
            except OSError:
                raise _storage_error() from None
            try:
                identity = os.fstat(fd)
                if (
                    not stat.S_ISREG(identity.st_mode)
                    or stat.S_IMODE(identity.st_mode) != 0o600
                    or identity.st_uid != os.geteuid()
                    or identity.st_nlink != 1
                ):
                    raise _storage_error()
            except ResultStorageError:
                _close_fd(fd)
                try:
                    os.unlink(part_name, dir_fd=self._dir_fd)
                except OSError:
                    pass
                raise
            except OSError:
                _close_fd(fd)
                try:
                    os.unlink(part_name, dir_fd=self._dir_fd)
                except OSError:
                    pass
                raise _storage_error() from None
            return PersistentResultSink(
                max_bytes=max_bytes,
                dir_fd=self._dir_fd,
                fd=fd,
                part_name=part_name,
                final_name=final_name,
            )
        raise _storage_error()

    async def append(self, sink: ResultSink, data: bytes) -> None:
        self._require_started()
        if not isinstance(sink, PersistentResultSink):
            raise TypeError("sink does not belong to persistent storage")
        async with self._lock:
            if sink not in self._accounted:
                raise ResourceClosed("result sink is not active")
            current = self._accounted[sink]
            next_size = current + len(data)
            if next_size > sink.max_bytes:
                raise BufferLimitExceeded("result exceeds its configured limit")
            used = sum(self._accounted.values())
            if used + len(data) > self._quota_bytes:
                raise ResultStorageFull("persistent result quota exhausted")
            self._accounted[sink] = next_size
            try:
                await self._run_io(
                    sink.append_sync,
                    data,
                    self._min_free_bytes,
                )
            except _IOCancelled as cancelled:
                self._accounted[sink] = sink.size
                raise cancelled.cancellation
            except BaseException:
                self._accounted[sink] = sink.size
                raise

    async def seal(
        self,
        sink: ResultSink,
        *,
        metadata: Mapping[str, Any] | None = None,
        max_readers: int = 4,
    ) -> PersistentResultResource:
        self._require_started()
        if not isinstance(sink, PersistentResultSink):
            raise TypeError("sink does not belong to persistent storage")
        async with self._lock:
            if sink not in self._accounted:
                raise ResourceClosed("result sink is not active")
            try:
                identity = await self._run_io(sink.publish_sync)
            except _IOCancelled as cancelled:
                raise cancelled.cancellation
            resource = sink.finish_seal(
                identity=identity,
                metadata=metadata,
                max_readers=max_readers,
                run_io=self._run_io,
            )
            size = self._accounted.pop(sink)
            self._accounted[resource] = size
            return resource

    async def abort(self, sink: ResultSink) -> None:
        if not isinstance(sink, PersistentResultSink):
            raise TypeError("sink does not belong to persistent storage")
        async with self._lock:
            if sink not in self._accounted:
                return
            try:
                await self._run_io(sink.abort_sync)
            except _IOCancelled as cancelled:
                if sink._closed:
                    self._accounted.pop(sink, None)
                raise cancelled.cancellation
            self._accounted.pop(sink, None)

    async def destroy(self, resource: ResultResource) -> None:
        if not isinstance(resource, PersistentResultResource):
            raise TypeError("resource does not belong to persistent storage")
        async with self._lock:
            if resource not in self._accounted:
                return
            if not resource.begin_destroy():
                self._accounted.pop(resource, None)
                return
            try:
                await self._run_io(resource.delete_sync)
            except _IOCancelled as cancelled:
                resource.cancel_destroy()
                raise cancelled.cancellation
            except BaseException:
                resource.cancel_destroy()
                raise

            finish = asyncio.create_task(
                resource.finish_destroy("job content destroyed")
            )
            cancelled: asyncio.CancelledError | None = None
            try:
                await asyncio.shield(finish)
            except asyncio.CancelledError as error:
                cancelled = error
                while not finish.done():
                    try:
                        await asyncio.shield(finish)
                    except asyncio.CancelledError:
                        continue
            self._accounted.pop(resource, None)
            if cancelled is not None:
                raise cancelled
            finish.result()

    async def _close_impl(self) -> None:
        async with self._lock:
            if not self._started:
                self._shutdown_executor()
                return
            failed = False
            for item in tuple(self._accounted):
                try:
                    if isinstance(item, PersistentResultSink):
                        await self._run_io(item.abort_sync)
                    elif isinstance(item, PersistentResultResource):
                        if item.begin_destroy():
                            await self._run_io(item.delete_sync)
                            await item.finish_destroy("result store closed")
                except BaseException:
                    if isinstance(item, PersistentResultResource):
                        item.cancel_destroy()
                    failed = True
                else:
                    self._accounted.pop(item, None)
            if failed:
                raise ResultStorageError("persistent result cleanup failed")
            try:
                await self._run_io(fcntl.flock, self._dir_fd, fcntl.LOCK_UN)
                await self._run_io(_close_fd, self._dir_fd)
            except _IOCancelled:
                raise AssertionError("shielded close unexpectedly cancelled") from None
            self._dir_fd = -1
            self._started = False
            self._shutdown_executor()

    async def close(self) -> None:
        task = asyncio.create_task(self._close_impl())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancellation:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            try:
                task.result()
            except BaseException:
                pass
            raise cancellation


__all__ = [
    "PersistentResultReader",
    "PersistentResultResource",
    "PersistentResultSink",
    "PersistentResultStore",
]
