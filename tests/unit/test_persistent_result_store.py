"""M2-08 final-MP4 persistent-cache safety and lifecycle tests."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path

import pytest

import app.core.persistent_result_store as persistent_store_module
from app.core.config import ResultStorageMode, RuntimeSettings
from app.core.job_registry import JobGone, JobRegistry, JobState
from app.core.memory_store import ReaderCancelled
from app.core.persistent_result_store import PersistentResultStore
from app.core.result_store import (
    ResultStorageConfigurationError,
    ResultStorageError,
    ResultStorageFull,
)


PARAMS = {
    "width": 768,
    "height": 768,
    "duration_seconds": 5,
    "steps": 1,
    "seed": 1,
    "audio": False,
}


def _root(tmp_path: Path, name: str = "results") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


async def _ready(
    registry: JobRegistry,
    *,
    payload: bytes = b"final-fragmented-mp4",
) -> tuple[str, bytes]:
    created = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="private prompt",
        params=PARAMS,
    )
    submission = await registry.submit_job(
        "owner", created.job.job_id, queue_seq=1
    )
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="worker-0",
    )
    assert lease is not None
    await registry.mark_encoding(created.job.job_id, run_epoch=lease.run_epoch)
    await registry.append_result_chunk(
        created.job.job_id,
        run_epoch=lease.run_epoch,
        data=payload[:7],
    )
    await registry.append_result_chunk(
        created.job.job_id,
        run_epoch=lease.run_epoch,
        data=payload[7:],
    )
    ready = await registry.complete_result(
        created.job.job_id,
        run_epoch=lease.run_epoch,
    )
    assert ready.state is JobState.READY
    assert ready.result is not None
    assert ready.result.metadata["storage_mode"] == "persistent"
    return created.job.job_id, payload


async def test_persistent_result_is_atomic_downloadable_and_ack_deleted(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    registry = JobRegistry(max_result_bytes=1024, result_store=store)
    try:
        job_id, payload = await _ready(registry)
        entries = list(root.iterdir())
        assert len(entries) == 1
        assert entries[0].name.startswith("h3-result-")
        assert entries[0].suffix == ".mp4"
        assert entries[0].stat().st_mode & 0o777 == 0o600
        assert "owner" not in entries[0].name
        assert job_id not in entries[0].name

        reader = await registry.open_result("owner", job_id)
        downloaded = b"".join(
            [bytes(chunk) async for chunk in reader.iter_chunks()]
        )
        assert downloaded == payload
        await registry.ack_result(
            "owner",
            job_id,
            size_bytes=len(payload),
        )
        assert list(root.iterdir()) == []
        with pytest.raises(JobGone):
            await registry.get_owned("owner", job_id)
    finally:
        await registry.shutdown()
        await store.close()


async def test_persistent_delete_and_ttl_revoke_readers_and_remove_file(
    tmp_path: Path,
) -> None:
    class Clock:
        now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=4096, min_free_bytes=0)
    await store.startup()
    registry = JobRegistry(
        max_result_bytes=2048,
        result_ttl_seconds=2,
        clock=clock,
        result_store=store,
    )
    try:
        first_id, _payload = await _ready(registry, payload=b"a" * 1536)
        reader = await registry.open_result("owner", first_id)
        stream = reader.iter_chunks()
        first = await anext(stream)
        first.release()
        await registry.delete_job("owner", first_id)
        with pytest.raises(ReaderCancelled):
            await anext(stream)
        assert list(root.iterdir()) == []

        second_id, _payload = await _ready(registry)
        clock.now = 3.0
        report = await registry.sweep()
        assert report.results_expired == 1
        assert list(root.iterdir()) == []
        with pytest.raises(JobGone):
            await registry.get_owned("owner", second_id)
    finally:
        await registry.shutdown()
        await store.close()


async def test_partial_results_are_removed_on_failure_cancel_and_shutdown(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=4096, min_free_bytes=0)
    await store.startup()
    registry = JobRegistry(max_result_bytes=2048, result_store=store)

    async def partial_job() -> tuple[str, int]:
        created = await registry.create_job(
            "owner", mode="t2v", prompt="private", params=PARAMS
        )
        submitted = await registry.submit_job(
            "owner", created.job.job_id, queue_seq=1
        )
        lease = await registry.assign_job(
            created.job.job_id,
            enqueue_token=submitted.enqueue_token,
            worker_id="worker-0",
        )
        assert lease is not None
        await registry.mark_encoding(created.job.job_id, run_epoch=lease.run_epoch)
        await registry.append_result_chunk(
            created.job.job_id, run_epoch=lease.run_epoch, data=b"partial"
        )
        assert len([entry for entry in root.iterdir() if entry.suffix == ".part"]) == 1
        return created.job.job_id, lease.run_epoch

    failed_id, failed_epoch = await partial_job()
    await registry.fail_job(
        failed_id, run_epoch=failed_epoch, error_code="ENCODING_FAILED"
    )
    assert list(root.iterdir()) == []

    cancelled_id, _cancelled_epoch = await partial_job()
    cancelled = await registry.delete_job("owner", cancelled_id)
    assert cancelled.running
    assert list(root.iterdir()) == []

    _ready_id, _payload = await _ready(registry)
    assert len(list(root.iterdir())) == 1
    await registry.shutdown()
    assert list(root.iterdir()) == []
    await store.close()


async def test_persistent_startup_removes_only_strict_managed_orphans(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "clean")
    (root / (".h3-result-" + "a" * 32 + ".part")).write_bytes(b"partial")
    (root / ("h3-result-" + "b" * 32 + ".mp4")).write_bytes(b"final")
    for item in root.iterdir():
        item.chmod(0o600)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    assert list(root.iterdir()) == []
    await store.close()

    unsafe = _root(tmp_path, "unsafe")
    managed = unsafe / ("h3-result-" + "c" * 32 + ".mp4")
    managed.write_bytes(b"must survive failed validation")
    managed.chmod(0o600)
    (unsafe / "operator-note.txt").write_text("do not delete", encoding="utf-8")
    rejected = PersistentResultStore(unsafe, quota_bytes=1024, min_free_bytes=0)
    with pytest.raises(ResultStorageConfigurationError):
        await rejected.startup()
    assert (unsafe / "operator-note.txt").read_text(encoding="utf-8") == "do not delete"
    assert managed.read_bytes() == b"must survive failed validation"


async def test_persistent_root_rejects_symlink_permissions_and_second_owner(
    tmp_path: Path,
) -> None:
    real = _root(tmp_path, "real")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ResultStorageConfigurationError):
        await PersistentResultStore(
            link, quota_bytes=1024, min_free_bytes=0
        ).startup()

    permissive = _root(tmp_path, "permissive")
    permissive.chmod(0o755)
    with pytest.raises(ResultStorageConfigurationError):
        await PersistentResultStore(
            permissive, quota_bytes=1024, min_free_bytes=0
        ).startup()

    first = PersistentResultStore(real, quota_bytes=1024, min_free_bytes=0)
    second = PersistentResultStore(real, quota_bytes=1024, min_free_bytes=0)
    await first.startup()
    try:
        with pytest.raises(ResultStorageConfigurationError):
            await second.startup()
    finally:
        await first.close()


async def test_quota_and_failed_unlink_are_fail_closed_and_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=8, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=32)
    with pytest.raises(ResultStorageFull):
        await store.append(sink, b"x" * 9)
    await store.abort(sink)
    assert list(root.iterdir()) == []
    await store.close()

    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    registry = JobRegistry(max_result_bytes=1024, result_store=store)
    job_id, payload = await _ready(registry)
    original_unlink = os.unlink

    def fail_unlink(*_args: object, **_kwargs: object) -> None:
        raise OSError("private path must not escape")

    monkeypatch.setattr(os, "unlink", fail_unlink)
    with pytest.raises(ResultStorageError, match="storage failed"):
        await registry.ack_result(
            "owner",
            job_id,
            size_bytes=len(payload),
        )
    assert (await registry.get_owned("owner", job_id)).state is JobState.READY
    monkeypatch.setattr(os, "unlink", original_unlink)
    await registry.ack_result(
        "owner",
        job_id,
        size_bytes=len(payload),
    )
    assert list(root.iterdir()) == []
    await registry.shutdown()
    await store.close()


def test_result_storage_configuration_is_deployment_only(tmp_path: Path) -> None:
    root = _root(tmp_path)
    configured = RuntimeSettings(
        result_storage_mode=ResultStorageMode.PERSISTENT,
        result_storage_directory=root,
    )
    assert configured.result_storage_mode is ResultStorageMode.PERSISTENT
    with pytest.raises(ValueError):
        RuntimeSettings(result_storage_mode=ResultStorageMode.PERSISTENT)
    with pytest.raises(ValueError):
        RuntimeSettings(result_storage_directory=root)


async def test_final_publication_never_replaces_a_colliding_name(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"private-video")
    collision = root / sink._final_name
    collision.write_bytes(b"operator-data")
    collision.chmod(0o600)

    with pytest.raises(ResultStorageError):
        await store.seal(sink)
    assert collision.read_bytes() == b"operator-data"
    collision.unlink()
    resource = await store.seal(sink)
    await store.destroy(resource)
    await store.close()


async def test_publication_fails_closed_without_renameat2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"private-video")
    monkeypatch.setattr(persistent_store_module, "_LIBC_RENAMEAT2", None)
    with pytest.raises(ResultStorageError):
        await store.seal(sink)
    entries = list(root.iterdir())
    assert len(entries) == 1
    assert entries[0].suffix == ".part"
    await store.abort(sink)
    await store.close()


async def test_unlink_directory_fsync_failure_is_retryable_and_keeps_fd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"final")
    resource = await store.seal(sink)
    retained_fd = resource._fd
    original_fsync = os.fsync
    calls = 0

    def fail_result_directory_once(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("simulated directory fsync failure")
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_result_directory_once)
    with pytest.raises(ResultStorageError):
        await store.destroy(resource)
    assert os.fstat(retained_fd).st_size == len(b"final")
    assert resource._destroyed is False
    assert resource._delete_pending is False

    # The retry only has to durably sync the already-completed unlink.
    await store.destroy(resource)
    with pytest.raises(OSError):
        os.fstat(retained_fd)
    assert list(root.iterdir()) == []
    await store.close()


async def test_reader_rejects_unsafe_retained_fd_without_leaking_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"final")
    resource = await store.seal(sink)
    reader = resource.open_reader()
    original_dup = os.dup
    duplicate = -1

    def capture_dup(fd: int) -> int:
        nonlocal duplicate
        duplicate = original_dup(fd)
        return duplicate

    os.fchmod(resource._fd, 0o640)
    monkeypatch.setattr(os, "dup", capture_dup)
    with pytest.raises(ResultStorageError):
        await anext(reader.iter_chunks())
    assert duplicate >= 0
    with pytest.raises(OSError):
        os.fstat(duplicate)

    os.fchmod(resource._fd, 0o600)
    await store.destroy(resource)
    await store.close()


async def test_pread_oserror_is_normalized_and_reader_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"final")
    resource = await store.seal(sink)
    reader = resource.open_reader()

    def fail_pread(*_args: object) -> bytes:
        raise OSError("/private/result/path: simulated disk failure")

    monkeypatch.setattr(os, "pread", fail_pread)
    with pytest.raises(ResultStorageError) as failure:
        await anext(reader.iter_chunks())
    assert str(failure.value) == "final result storage failed"
    assert "private" not in str(failure.value)
    assert reader._closed is True
    assert reader.lease_id not in resource._leases

    await store.destroy(resource)
    await store.close()


async def test_cancelled_lazy_open_closes_settled_duplicate_fd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    await store.append(sink, b"final")
    resource = await store.seal(sink)
    reader = resource.open_reader()
    original_duplicate = type(resource).duplicate_fd_sync
    original_dup = os.dup
    duplicate = -1

    def capture_dup(fd: int) -> int:
        nonlocal duplicate
        duplicate = original_dup(fd)
        return duplicate

    def slow_duplicate(self) -> int:
        result = original_duplicate(self)
        time.sleep(0.05)
        return result

    monkeypatch.setattr(os, "dup", capture_dup)
    monkeypatch.setattr(type(resource), "duplicate_fd_sync", slow_duplicate)
    stream = reader.iter_chunks()
    read_task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.01)
    read_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read_task
    assert duplicate >= 0
    with pytest.raises(OSError):
        os.fstat(duplicate)
    assert reader._closed is True

    await store.destroy(resource)
    await store.close()


async def test_slow_filesystem_io_does_not_block_loop_and_cancellation_settles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    original_append = sink.append_sync

    def slow_append(data: bytes, min_free_bytes: int) -> None:
        time.sleep(0.08)
        original_append(data, min_free_bytes)

    monkeypatch.setattr(
        type(sink),
        "append_sync",
        lambda self, data, reserve: slow_append(data, reserve),
    )
    append_task = asyncio.create_task(store.append(sink, b"final"))
    ticks = 0
    while not append_task.done():
        await asyncio.sleep(0.005)
        ticks += 1
        if ticks == 2:
            append_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await append_task
    assert ticks >= 5
    assert sink.size == len(b"final")

    # Cancellation did not return early: state reflects the settled write and
    # normal cleanup removes it safely.
    await store.abort(sink)
    assert list(root.iterdir()) == []
    await store.close()


async def test_cancelled_sink_creation_cleanup_failure_remains_accounted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    original_create = store._create_sink_sync
    original_unlink = os.unlink

    def slow_create(max_bytes: int):
        result = original_create(max_bytes)
        time.sleep(0.05)
        return result

    monkeypatch.setattr(store, "_create_sink_sync", slow_create)
    create_task = asyncio.create_task(store.create_sink(max_bytes=1024))
    await asyncio.sleep(0.01)
    create_task.cancel()

    def fail_unlink(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated cleanup failure")

    monkeypatch.setattr(os, "unlink", fail_unlink)
    with pytest.raises(asyncio.CancelledError):
        await create_task
    assert len(store._accounted) == 1
    orphan = next(iter(store._accounted))
    assert orphan._fd >= 0
    assert len(list(root.iterdir())) == 1

    monkeypatch.setattr(os, "unlink", original_unlink)
    await store.close()
    assert list(root.iterdir()) == []


async def test_minimum_free_space_is_enforced_at_startup_and_append(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    real_statvfs = os.statvfs
    real = real_statvfs(root)

    class FakeStatvfs:
        f_bavail = 1
        f_frsize = 1

    monkeypatch.setattr(os, "statvfs", lambda _target: FakeStatvfs())
    rejected = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=2)
    with pytest.raises(ResultStorageConfigurationError):
        await rejected.startup()

    monkeypatch.setattr(os, "statvfs", real_statvfs)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    await store.startup()
    sink = await store.create_sink(max_bytes=1024)
    monkeypatch.setattr(os, "statvfs", lambda _target: FakeStatvfs())
    store._min_free_bytes = 1
    with pytest.raises(ResultStorageFull):
        await store.append(sink, b"xx")
    assert sink.size == 0
    monkeypatch.setattr(os, "statvfs", real_statvfs)
    await store.abort(sink)
    await store.close()


async def test_result_root_owner_mismatch_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _root(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: root.stat().st_uid + 1)
    store = PersistentResultStore(root, quota_bytes=1024, min_free_bytes=0)
    with pytest.raises(ResultStorageConfigurationError):
        await store.startup()
