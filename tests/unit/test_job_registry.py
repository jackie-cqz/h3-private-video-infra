"""Lifecycle tests for RAM job state and selectable final-result storage."""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from app.core.job_registry import (
    AckMismatch,
    IdempotencyConflict,
    JobGone,
    JobNotFound,
    JobRegistry,
    JobState,
)
from app.core.config import ResultStorageMode
from app.core.memory_store import ResourceClosed
from app.core.result_store import MemoryResultStore, ResultStorageError


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


PARAMS = {
    "width": 768,
    "height": 768,
    "duration_seconds": 5,
    "steps": 20,
    "seed": 1,
    "audio": False,
}


class FlakyMemoryResultStore(MemoryResultStore):
    """Memory semantics with deterministic cleanup failures for lifecycle tests."""

    mode = ResultStorageMode.MEMORY

    def __init__(
        self,
        *,
        abort_failures: int = 0,
        destroy_failures: int = 0,
    ) -> None:
        self.abort_failures = abort_failures
        self.destroy_failures = destroy_failures

    async def abort(self, sink) -> None:
        if self.abort_failures:
            self.abort_failures -= 1
            raise ResultStorageError("private cleanup detail")
        await super().abort(sink)

    async def destroy(self, resource) -> None:
        if self.destroy_failures:
            self.destroy_failures -= 1
            raise ResultStorageError("private cleanup detail")
        await super().destroy(resource)


async def _ready_job(registry: JobRegistry, *, owner: str = "owner") -> str:
    created = await registry.create_job(
        owner,
        mode="t2v",
        prompt="private prompt",
        params=PARAMS,
    )
    job_id = created.job.job_id
    submission = await registry.submit_job(owner, job_id, queue_seq=1)
    lease = await registry.assign_job(
        job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None
    await registry.mark_encoding(job_id, run_epoch=lease.run_epoch)
    await registry.append_result_chunk(
        job_id,
        run_epoch=lease.run_epoch,
        data=b"mock-mp4",
    )
    await registry.complete_result(job_id, run_epoch=lease.run_epoch)
    return job_id


async def test_create_is_owner_scoped_and_idempotent() -> None:
    registry = JobRegistry()
    fingerprint = hashlib.sha256(b"canonical-body").digest()
    first = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="secret",
        params=PARAMS,
        idempotency_key="create-1",
        request_fingerprint=fingerprint,
    )
    replay = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="secret",
        params=PARAMS,
        idempotency_key="create-1",
        request_fingerprint=fingerprint,
    )

    assert replay.replayed
    assert replay.job.job_id == first.job.job_id
    with pytest.raises(IdempotencyConflict):
        await registry.create_job(
            "owner",
            mode="t2v",
            prompt="changed",
            params=PARAMS,
            idempotency_key="create-1",
            request_fingerprint=hashlib.sha256(b"changed").digest(),
        )
    with pytest.raises(JobNotFound):
        await registry.get_owned("other", first.job.job_id)


async def test_i2v_upload_submit_result_ack_and_tombstone() -> None:
    registry = JobRegistry()
    created = await registry.create_job(
        "owner",
        mode="i2v",
        prompt="secret",
        params=PARAMS,
        asset_limits={"input_image": 1024},
    )
    asset_id = created.job.assets[0].asset_id
    payload = b"image-bytes"
    upload = await registry.begin_asset_upload(
        "owner",
        created.job.job_id,
        asset_id,
        content_length=len(payload),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
    )
    upload.append(payload)
    upload.finish()
    await registry.commit_asset_upload("owner", created.job.job_id, asset_id, upload)

    submission = await registry.submit_job("owner", created.job.job_id, queue_seq=1)
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None
    asset_buffer = lease.take_asset("input_image")
    assert bytes(asset_buffer) == payload
    lease.assets["input_image"] = asset_buffer
    lease.clear_sensitive()
    assert asset_buffer == bytearray()
    assert lease.assets == {}
    await registry.mark_encoding(created.job.job_id, run_epoch=lease.run_epoch)
    await registry.append_result_chunk(
        created.job.job_id,
        run_epoch=lease.run_epoch,
        data=b"mp4-result",
    )
    ready = await registry.complete_result(
        created.job.job_id,
        run_epoch=lease.run_epoch,
    )
    assert ready.state is JobState.READY
    assert ready.result is not None

    reader = await registry.open_result("owner", created.job.job_id)
    result = b"".join([bytes(chunk) async for chunk in reader.iter_chunks()])
    assert result == b"mp4-result"

    with pytest.raises(AckMismatch):
        await registry.ack_result(
            "owner",
            created.job.job_id,
            size_bytes=len(result) + 1,
        )
    assert (await registry.get_owned("owner", created.job.job_id)).state is JobState.READY

    acknowledged = await registry.ack_result(
        "owner",
        created.job.job_id,
        size_bytes=len(result),
    )
    assert acknowledged.state is JobState.PURGED
    assert (await registry.ack_result(
        "owner",
        created.job.job_id,
        size_bytes=len(result),
    )).replayed
    with pytest.raises(JobGone):
        await registry.get_owned("owner", created.job.job_id)
    with pytest.raises(JobNotFound):
        await registry.get_owned("other", created.job.job_id)


async def test_hard_result_ttl_does_not_extend_when_read() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, result_ttl_seconds=10, tombstone_ttl_seconds=3)
    job_id = await _ready_job(registry)
    clock.advance(9)
    reader = await registry.open_result("owner", job_id)
    _ = b"".join([bytes(chunk) async for chunk in reader.iter_chunks()])
    clock.advance(2)

    report = await registry.sweep()
    assert report.results_expired == 1
    with pytest.raises(JobGone):
        await registry.get_owned("owner", job_id)
    clock.advance(4)
    await registry.sweep()
    with pytest.raises(JobNotFound):
        await registry.get_owned("owner", job_id)


async def test_slow_and_interrupted_result_read_can_restart_from_zero() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, result_ttl_seconds=600)
    created = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="private prompt",
        params=PARAMS,
    )
    job_id = created.job.job_id
    submission = await registry.submit_job("owner", job_id, queue_seq=1)
    lease = await registry.assign_job(
        job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None
    await registry.mark_encoding(job_id, run_epoch=lease.run_epoch)
    chunks = (b"first-fragment", b"second-fragment", b"third-fragment")
    for chunk in chunks:
        await registry.append_result_chunk(
            job_id,
            run_epoch=lease.run_epoch,
            data=chunk,
        )
    ready = await registry.complete_result(job_id, run_epoch=lease.run_epoch)
    assert ready.result is not None

    slow_reader = await registry.open_result("owner", job_id)
    slow_media = bytearray()
    async for chunk in slow_reader.iter_chunks():
        slow_media.extend(chunk)
        clock.advance(1)
        await asyncio.sleep(0)
    assert bytes(slow_media) == b"".join(chunks)
    assert (await registry.get_owned("owner", job_id)).expires_in_seconds == 597

    interrupted_reader = await registry.open_result("owner", job_id)
    interrupted_stream = interrupted_reader.iter_chunks()
    assert bytes(await anext(interrupted_stream)) == chunks[0]
    await interrupted_stream.aclose()
    assert interrupted_reader.closed
    assert (await registry.get_owned("owner", job_id)).state is JobState.READY

    retry_reader = await registry.open_result("owner", job_id)
    retry_media = b"".join(
        [bytes(chunk) async for chunk in retry_reader.iter_chunks()]
    )
    assert retry_media == b"".join(chunks)
    acknowledged = await registry.ack_result(
        "owner",
        job_id,
        size_bytes=len(retry_media),
    )
    assert acknowledged.state is JobState.PURGED


async def test_pressure_ttl_only_shortens_existing_and_future_results() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, result_ttl_seconds=600)
    first = await _ready_job(registry)
    assert (await registry.get_owned("owner", first)).expires_in_seconds == 600

    assert await registry.tighten_ready_deadlines(max_remaining_seconds=120) == 1
    await registry.set_result_ttl_cap(120)
    assert (await registry.get_owned("owner", first)).expires_in_seconds == 120
    second = await _ready_job(registry)
    assert (await registry.get_owned("owner", second)).expires_in_seconds == 120

    # Pressure recovery only affects future READY results. Existing hard
    # deadlines remain shortened per DEC-008.
    await registry.set_result_ttl_cap(None)
    clock.advance(10)
    assert (await registry.get_owned("owner", first)).expires_in_seconds == 110
    third = await _ready_job(registry)
    assert (await registry.get_owned("owner", third)).expires_in_seconds == 600


async def test_pressure_cleanup_rechecks_state_and_orders_oldest_ready() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock)
    first = await _ready_job(registry)
    clock.advance(1)
    second = await _ready_job(registry)
    created = await registry.create_job(
        "owner", mode="t2v", prompt="secret", params=PARAMS
    )

    assert await registry.oldest_ready_job_ids(limit=1) == (first,)
    candidates = await registry.non_running_job_ids()
    assert candidates[0] == first
    assert set(candidates[1:]) == {second, created.job.job_id}
    assert await registry.purge_if_non_running(first, reason="memory-critical")
    with pytest.raises(JobGone):
        await registry.get_owned("owner", first)

    submission = await registry.submit_job(
        "owner", created.job.job_id, queue_seq=1
    )
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None
    assert not await registry.purge_if_non_running(
        created.job.job_id, reason="memory-emergency"
    )
    assert (await registry.get_owned("owner", created.job.job_id)).state is (
        JobState.RUNNING
    )


async def test_hard_deadline_lazily_blocks_new_reader_before_sweeper_runs() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, result_ttl_seconds=10)
    job_id = await _ready_job(registry)
    clock.advance(10)

    with pytest.raises(JobGone):
        await registry.open_result("owner", job_id)
    with pytest.raises(JobGone):
        await registry.get_owned("owner", job_id)


async def test_ack_crossing_hard_deadline_is_idempotent_purged() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, result_ttl_seconds=10)
    job_id = await _ready_job(registry)
    ready = await registry.get_owned("owner", job_id)
    assert ready.result is not None
    clock.advance(10)

    outcome = await registry.ack_result(
        "owner",
        job_id,
        size_bytes=ready.result.size,
    )
    assert outcome.state is JobState.PURGED
    assert outcome.replayed


async def test_running_delete_cancels_lease_and_retains_sanitized_state_briefly() -> None:
    clock = Clock()
    registry = JobRegistry(clock=clock, terminal_ttl_seconds=5)
    created = await registry.create_job(
        "owner", mode="t2v", prompt="secret", params=PARAMS
    )
    submission = await registry.submit_job("owner", created.job.job_id, queue_seq=1)
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None

    outcome = await registry.delete_job("owner", created.job.job_id)
    assert outcome.running
    assert lease.cancel_event.is_set()
    snapshot = await registry.get_owned("owner", created.job.job_id)
    assert snapshot.state is JobState.CANCELLED
    assert snapshot.result is None
    clock.advance(6)
    assert (await registry.sweep()).terminal_jobs_purged == 1


async def test_failed_cleanup_terminalizes_run_and_sweeper_retries_handle() -> None:
    store = FlakyMemoryResultStore(abort_failures=1)
    registry = JobRegistry(result_store=store)
    created = await registry.create_job(
        "owner", mode="t2v", prompt="secret", params=PARAMS
    )
    submission = await registry.submit_job("owner", created.job.job_id, queue_seq=1)
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None
    await registry.mark_encoding(created.job.job_id, run_epoch=lease.run_epoch)
    await registry.append_result_chunk(
        created.job.job_id,
        run_epoch=lease.run_epoch,
        data=b"partial",
    )

    with pytest.raises(ResultStorageError, match="storage failed"):
        await registry.fail_job(
            created.job.job_id,
            run_epoch=lease.run_epoch,
            error_code="ENCODING_FAILED",
        )

    snapshot = await registry.get_owned("owner", created.job.job_id)
    assert snapshot.state is JobState.FAILED
    assert snapshot.error_code == "RESULT_STORAGE_FAILED"
    assert lease.cancel_event.is_set()

    # Retry occurs before terminal TTL and leaves a real terminal state, not
    # the former ENCODING state or a fabricated READY result.
    await registry.sweep()
    assert store.abort_failures == 0
    retried = await registry.get_owned("owner", created.job.job_id)
    assert retried.state is JobState.FAILED
    assert retried.result is None


async def test_cancel_cleanup_failure_stays_cancelled_and_is_retryable() -> None:
    store = FlakyMemoryResultStore(abort_failures=1)
    registry = JobRegistry(result_store=store)
    created = await registry.create_job(
        "owner", mode="t2v", prompt="secret", params=PARAMS
    )
    submission = await registry.submit_job("owner", created.job.job_id, queue_seq=1)
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="mock-0",
    )
    assert lease is not None

    with pytest.raises(ResultStorageError):
        await registry.delete_job("owner", created.job.job_id)
    assert lease.cancel_event.is_set()
    assert (await registry.get_owned("owner", created.job.job_id)).state is (
        JobState.CANCELLED
    )

    retried = await registry.delete_job("owner", created.job.job_id)
    assert retried.previous_state is JobState.CANCELLED
    assert store.abort_failures == 0


async def test_sweep_isolates_one_storage_failure_and_retries_next_tick() -> None:
    clock = Clock()
    store = FlakyMemoryResultStore(destroy_failures=1)
    registry = JobRegistry(
        clock=clock,
        result_ttl_seconds=10,
        result_store=store,
    )
    first_id = await _ready_job(registry)
    second_id = await _ready_job(registry)
    clock.advance(10)

    first_report = await registry.sweep()
    assert first_report.results_expired == 1
    with pytest.raises(JobGone):
        await registry.get_owned("owner", second_id)

    second_report = await registry.sweep()
    assert second_report.results_expired == 1
    with pytest.raises(JobGone):
        await registry.get_owned("owner", first_id)


async def test_concurrent_ack_delete_and_duplicate_delete_are_idempotent() -> None:
    registry = JobRegistry()
    job_id = await _ready_job(registry)
    ready = await registry.get_owned("owner", job_id)
    assert ready.result is not None

    ack, deleted = await asyncio.gather(
        registry.ack_result(
            "owner",
            job_id,
            size_bytes=ready.result.size,
        ),
        registry.delete_job("owner", job_id),
    )
    assert ack.state is JobState.PURGED
    assert deleted.previous_state in {JobState.READY, JobState.PURGED}
    duplicate = await registry.delete_job("owner", job_id)
    assert duplicate.previous_state is JobState.PURGED


async def test_stale_upload_abort_does_not_mask_current_upload() -> None:
    registry = JobRegistry()
    created = await registry.create_job(
        "owner",
        mode="i2v",
        prompt="secret",
        params=PARAMS,
        asset_limits={"input_image": 1024},
    )
    job_id = created.job.job_id
    asset_id = created.job.assets[0].asset_id
    first_payload = b"first"
    second_payload = b"second"
    first = await registry.begin_asset_upload(
        "owner",
        job_id,
        asset_id,
        content_length=len(first_payload),
        expected_sha256=hashlib.sha256(first_payload).hexdigest(),
    )
    second = await registry.begin_asset_upload(
        "owner",
        job_id,
        asset_id,
        content_length=len(second_payload),
        expected_sha256=hashlib.sha256(second_payload).hexdigest(),
    )

    await registry.abort_asset_upload("owner", job_id, asset_id, first)
    assert (await registry.get_owned("owner", job_id)).state is JobState.UPLOADING
    second.append(second_payload)
    second.finish()
    await registry.commit_asset_upload("owner", job_id, asset_id, second)
    assert (await registry.get_owned("owner", job_id)).state is JobState.CREATED


async def test_shutdown_purges_all_content_and_rejects_new_jobs() -> None:
    registry = JobRegistry()
    job_id = await _ready_job(registry)

    await registry.shutdown()

    with pytest.raises(JobNotFound):
        await registry.get_owned("owner", job_id)
    with pytest.raises(ResourceClosed):
        await registry.create_job(
            "owner",
            mode="t2v",
            prompt="new",
            params=PARAMS,
        )
