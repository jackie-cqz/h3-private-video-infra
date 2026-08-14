from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field

import pytest

from app.core.memory_store import BufferLimitExceeded
from app.core.scheduler import (
    OwnerSubmissionLimitError,
    QueueFullError,
    Scheduler,
    SchedulerDrainingError,
    WorkerState,
)
from app.mock.worker import MOCK_MP4_BYTES, MockWorker, MockWorkerConfig


@dataclass(slots=True)
class _Submission:
    enqueue_token: str


@dataclass(slots=True)
class _Lease:
    run_epoch: int
    cancel_event: asyncio.Event


@dataclass(slots=True)
class _Job:
    owner_id: str
    state: str = "CREATED"
    enqueue_token: str | None = None
    queue_seq: int | None = None
    worker_id: str | None = None
    run_epoch: int = 0
    cancel_event: asyncio.Event | None = None
    chunks: list[bytes] = field(default_factory=list)
    error_code: str | None = None
    metadata: dict[str, object] | None = None


class _FakeRegistry:
    def __init__(self) -> None:
        self.jobs: dict[str, _Job] = {}
        self.assignment_order: list[str] = []
        self.active_workers: set[str] = set()
        self.peak_active_workers = 0
        self.assigned_events: dict[str, asyncio.Event] = {}

    def add(self, job_id: str, owner_id: str) -> None:
        self.jobs[job_id] = _Job(owner_id=owner_id)
        self.assigned_events[job_id] = asyncio.Event()

    async def submit_job(
        self,
        owner_id: str,
        job_id: str,
        *,
        queue_seq: int | None = None,
    ) -> _Submission:
        job = self.jobs[job_id]
        assert job.owner_id == owner_id
        assert job.state == "CREATED"
        job.state = "QUEUED"
        job.queue_seq = queue_seq
        job.enqueue_token = f"lease-{job_id}-{queue_seq}"
        return _Submission(job.enqueue_token)

    async def assign_job(
        self,
        job_id: str,
        *,
        enqueue_token: str,
        worker_id: str,
    ) -> _Lease | None:
        job = self.jobs[job_id]
        if job.state != "QUEUED" or job.enqueue_token != enqueue_token:
            return None
        assert worker_id not in self.active_workers
        self.active_workers.add(worker_id)
        self.peak_active_workers = max(self.peak_active_workers, len(self.active_workers))
        job.state = "RUNNING"
        job.worker_id = worker_id
        job.run_epoch += 1
        job.cancel_event = asyncio.Event()
        self.assignment_order.append(job_id)
        self.assigned_events[job_id].set()
        return _Lease(job.run_epoch, job.cancel_event)

    async def mark_encoding(self, job_id: str, *, run_epoch: int) -> None:
        job = self._current(job_id, run_epoch)
        assert job.state == "RUNNING"
        job.state = "ENCODING"

    async def append_result_chunk(
        self,
        job_id: str,
        *,
        run_epoch: int,
        data: bytes,
    ) -> None:
        job = self._current(job_id, run_epoch)
        assert job.state == "ENCODING"
        job.chunks.append(bytes(data))

    async def complete_result(
        self,
        job_id: str,
        *,
        run_epoch: int,
        metadata: dict[str, object] | None = None,
    ) -> None:
        job = self._current(job_id, run_epoch)
        assert job.state == "ENCODING"
        assert not job.cancel_event.is_set()
        job.state = "READY"
        job.metadata = metadata
        self._release_worker(job)

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> None:
        job = self.jobs[job_id]
        if run_epoch is not None:
            self._current(job_id, run_epoch)
        job.state = "FAILED"
        job.error_code = error_code
        job.chunks.clear()
        self._release_worker(job)

    async def is_run_cancelled(self, job_id: str, *, run_epoch: int) -> bool:
        job = self.jobs[job_id]
        return (
            job.run_epoch != run_epoch
            or job.state in {"CANCELLED", "PURGED"}
            or job.cancel_event is None
            or job.cancel_event.is_set()
        )

    async def cancel_job(self, job_id: str) -> None:
        job = self.jobs[job_id]
        job.state = "CANCELLED"
        job.chunks.clear()
        if job.cancel_event is not None:
            job.cancel_event.set()
        self._release_worker(job)

    def result(self, job_id: str) -> bytes:
        return b"".join(self.jobs[job_id].chunks)

    def _current(self, job_id: str, run_epoch: int) -> _Job:
        job = self.jobs[job_id]
        assert job.run_epoch == run_epoch
        assert job.cancel_event is not None
        return job

    def _release_worker(self, job: _Job) -> None:
        if job.worker_id is not None:
            self.active_workers.discard(job.worker_id)


def _make_scheduler(
    registry: _FakeRegistry,
    *,
    worker_count: int = 1,
    queue_size: int = 16,
    owner_limit: int = 8,
    token_limit: int = 4,
    config: MockWorkerConfig | None = None,
) -> Scheduler:
    worker = MockWorker(registry, config=config or MockWorkerConfig(0, 0, 0, 31))
    return Scheduler(
        registry,
        worker,
        worker_count=worker_count,
        max_queue_size=queue_size,
        max_owner_submitted_jobs=owner_limit,
        max_token_running_jobs=token_limit,
    )


async def test_single_worker_consumes_jobs_in_global_fifo_order() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, owner_limit=10)
    for index in range(5):
        job_id = f"job-{index}"
        registry.add(job_id, "owner")
        receipt = await scheduler.submit(job_id=job_id, owner_id="owner", token_id="kid")
        assert receipt.queue_position == index + 1

    await scheduler.start()
    await scheduler.wait_idle(timeout=2)

    assert registry.assignment_order == [f"job-{index}" for index in range(5)]
    assert all(job.state == "READY" for job in registry.jobs.values())
    assert all(registry.result(job_id) == MOCK_MP4_BYTES for job_id in registry.jobs)
    assert hashlib.sha256(registry.result("job-0")).digest()
    await scheduler.shutdown()


async def test_queue_capacity_is_sixteen_waiting_jobs() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, queue_size=16, owner_limit=99)
    for index in range(17):
        registry.add(f"job-{index}", f"owner-{index}")
    for index in range(16):
        await scheduler.submit(
            job_id=f"job-{index}",
            owner_id=f"owner-{index}",
            token_id="kid",
        )

    with pytest.raises(QueueFullError) as error:
        await scheduler.submit(job_id="job-16", owner_id="owner-16", token_id="kid")
    assert error.value.code == "QUEUE_FULL"
    assert (await scheduler.snapshot()).queue_depth == 16
    await scheduler.shutdown()


async def test_memory_admission_blocks_new_submit_without_cancelling_queue() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, owner_limit=10)
    registry.add("existing", "owner")
    await scheduler.submit(job_id="existing", owner_id="owner", token_id="kid")

    await scheduler.set_memory_admission(blocked=True)
    assert not (await scheduler.snapshot()).accepting
    registry.add("new", "owner")
    with pytest.raises(SchedulerDrainingError):
        await scheduler.submit(job_id="new", owner_id="owner", token_id="kid")
    assert await scheduler.queue_position("existing") == 1

    await scheduler.set_memory_admission(blocked=False)
    assert (await scheduler.snapshot()).accepting
    await scheduler.submit(job_id="new", owner_id="owner", token_id="kid")
    await scheduler.shutdown()


async def test_emergency_cancel_removes_only_waiting_job() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, owner_limit=10)
    for job_id in ("one", "two"):
        registry.add(job_id, "owner")
        await scheduler.submit(job_id=job_id, owner_id="owner", token_id="kid")

    assert await scheduler.cancel_queued("one")
    assert not await scheduler.cancel_queued("missing")
    assert await scheduler.queue_position("two") == 1
    assert (await scheduler.snapshot()).queue_depth == 1
    await scheduler.shutdown()


async def test_owner_may_have_at_most_eight_submitted_jobs() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, queue_size=20, owner_limit=8)
    for index in range(9):
        registry.add(f"job-{index}", "owner")
    for index in range(8):
        await scheduler.submit(job_id=f"job-{index}", owner_id="owner", token_id="kid")

    with pytest.raises(OwnerSubmissionLimitError):
        await scheduler.submit(job_id="job-8", owner_id="owner", token_id="kid")
    await scheduler.shutdown()


async def test_token_running_limit_and_worker_single_concurrency() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(
        registry,
        worker_count=6,
        queue_size=20,
        owner_limit=20,
        token_limit=4,
        config=MockWorkerConfig(0.02, 0.02, 0, 64),
    )
    for index in range(10):
        registry.add(f"job-{index}", "owner")
        await scheduler.submit(job_id=f"job-{index}", owner_id="owner", token_id="same-kid")

    await scheduler.start()
    await scheduler.wait_idle(timeout=3)

    assert registry.peak_active_workers == 4
    assert len(registry.assignment_order) == 10
    assert all(job.state == "READY" for job in registry.jobs.values())
    await scheduler.shutdown()


async def test_m4_sustained_one_two_four_and_twenty_job_load() -> None:
    """Keep one four-slot scheduler alive across the complete M4-05 load shape."""

    registry = _FakeRegistry()
    scheduler = _make_scheduler(
        registry,
        worker_count=4,
        owner_limit=8,
        token_limit=4,
        config=MockWorkerConfig(0.01, 0.01, 0, 64),
    )
    await scheduler.start()
    next_index = 0

    async def run_batch(count: int) -> tuple[str, ...]:
        nonlocal next_index
        job_ids = tuple(
            f"m4-load-{index}" for index in range(next_index, next_index + count)
        )
        next_index += count
        assignment_start = len(registry.assignment_order)
        registry.peak_active_workers = 0
        for offset, job_id in enumerate(job_ids):
            registry.add(job_id, f"owner-{next_index}-{offset}")
            await scheduler.submit(
                job_id=job_id,
                owner_id=f"owner-{next_index}-{offset}",
                token_id="shared-load-token",
            )
        await scheduler.wait_idle(timeout=3)
        assert registry.peak_active_workers == count
        assert tuple(registry.assignment_order[assignment_start:]) == job_ids
        assert all(registry.jobs[job_id].state == "READY" for job_id in job_ids)
        return job_ids

    for concurrency in (1, 2, 4):
        await run_batch(concurrency)

    sustained: list[str] = []
    for _wave in range(5):
        sustained.extend(await run_batch(4))

    assert len(sustained) == 20
    assert len(set(sustained)) == 20
    assert all(registry.assignment_order.count(job_id) == 1 for job_id in sustained)
    assert sum(job.state == "READY" for job in registry.jobs.values()) == 27
    snapshot = await scheduler.snapshot()
    assert snapshot.queue_depth == 0
    assert snapshot.running_count == 0
    assert all(worker.state is WorkerState.IDLE for worker in snapshot.workers)
    await scheduler.shutdown()


async def test_running_cancellation_never_publishes_ready() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(
        registry,
        config=MockWorkerConfig(0.5, 0, 0, 64),
    )
    registry.add("job-cancel", "owner")
    await scheduler.submit(job_id="job-cancel", owner_id="owner", token_id="kid")
    await scheduler.start()
    await asyncio.wait_for(registry.assigned_events["job-cancel"].wait(), timeout=1)

    await registry.cancel_job("job-cancel")
    outcome = await scheduler.cancel("job-cancel")
    await scheduler.wait_idle(timeout=1)

    assert outcome.running is True
    assert registry.jobs["job-cancel"].state == "CANCELLED"
    assert registry.result("job-cancel") == b""
    await scheduler.shutdown()


async def test_worker_specific_executor_state_holds_only_the_degraded_slot() -> None:
    registry = _FakeRegistry()
    delegate = MockWorker(registry, config=MockWorkerConfig(0, 0, 0, 64))

    class Pool:
        def __init__(self) -> None:
            self.states = {
                "comfy-worker-0": WorkerState.DEGRADED,
                "comfy-worker-1": WorkerState.IDLE,
            }

        def state_for(self, worker_id: str) -> WorkerState:
            return self.states[worker_id]

        async def execute(self, job, *, worker_id: str, lease) -> None:
            await delegate.execute(job, worker_id=worker_id, lease=lease)

    pool = Pool()
    scheduler = Scheduler(
        registry,
        pool,  # type: ignore[arg-type]
        worker_count=2,
        worker_id_prefix="comfy-worker",
        max_queue_size=16,
        max_owner_submitted_jobs=8,
        max_token_running_jobs=4,
    )
    registry.add("job-healthy-slot", "owner")
    await scheduler.submit(
        job_id="job-healthy-slot",
        owner_id="owner",
        token_id="kid",
    )
    await scheduler.start()
    await scheduler.wait_idle(timeout=1)

    assert registry.jobs["job-healthy-slot"].worker_id == "comfy-worker-1"
    snapshot = await scheduler.snapshot()
    assert snapshot.workers[0].state is WorkerState.DEGRADED
    assert snapshot.workers[1].state is WorkerState.IDLE

    pool.states["comfy-worker-0"] = WorkerState.IDLE
    assert await scheduler.sync_executor_state("comfy-worker-0") is WorkerState.IDLE
    assert (await scheduler.snapshot()).workers[0].state is WorkerState.IDLE
    with pytest.raises(ValueError, match="worker id"):
        await scheduler.sync_executor_state("comfy-worker-9")
    await scheduler.shutdown()


async def test_unexpected_worker_failure_is_quarantined_without_replay_or_peer_loss() -> None:
    registry = _FakeRegistry()
    delegate = MockWorker(registry, config=MockWorkerConfig(0, 0, 0, 64))

    class Pool:
        def __init__(self) -> None:
            self.states = {
                f"comfy-worker-{index}": WorkerState.IDLE for index in range(4)
            }
            self.failed_job: str | None = None

        def state_for(self, worker_id: str) -> WorkerState:
            return self.states[worker_id]

        async def mark_unavailable(self, worker_id: str) -> None:
            self.states[worker_id] = WorkerState.OFFLINE

        async def execute(self, job, *, worker_id: str, lease) -> None:
            if worker_id == "comfy-worker-0" and self.failed_job is None:
                self.failed_job = job.job_id
                raise RuntimeError("private executor detail")
            await delegate.execute(job, worker_id=worker_id, lease=lease)

    pool = Pool()
    scheduler = Scheduler(
        registry,
        pool,  # type: ignore[arg-type]
        worker_count=4,
        worker_id_prefix="comfy-worker",
        max_queue_size=16,
        max_owner_submitted_jobs=8,
        max_token_running_jobs=4,
    )
    for index in range(8):
        registry.add(f"job-{index}", f"owner-{index}")
        await scheduler.submit(
            job_id=f"job-{index}",
            owner_id=f"owner-{index}",
            token_id=f"token-{index}",
        )
    await scheduler.start()
    await scheduler.wait_idle(timeout=2)

    assert pool.failed_job is not None
    failed = registry.jobs[pool.failed_job]
    assert failed.state == "FAILED"
    assert failed.error_code == "WORKER_UNAVAILABLE"
    assert registry.assignment_order.count(pool.failed_job) == 1
    assert all(
        job.state == "READY"
        for job_id, job in registry.jobs.items()
        if job_id != pool.failed_job
    )
    snapshot = await scheduler.snapshot()
    states = {worker.worker_id: worker.state for worker in snapshot.workers}
    assert states["comfy-worker-0"] is WorkerState.OFFLINE
    assert all(
        states[f"comfy-worker-{index}"] is WorkerState.IDLE
        for index in (1, 2, 3)
    )

    pool.states["comfy-worker-0"] = WorkerState.IDLE
    assert await scheduler.sync_executor_state("comfy-worker-0") is WorkerState.IDLE
    assert (await scheduler.snapshot()).workers[0].state is WorkerState.IDLE
    await scheduler.shutdown()


@pytest.mark.parametrize(
    ("stage", "expected_code"),
    [
        ("running", "GENERATION_FAILED"),
        ("encoding", "ENCODING_FAILED"),
        ("result", "RESULT_TOO_LARGE"),
    ],
)
async def test_injected_failure_discards_partial_result(
    stage: str,
    expected_code: str,
) -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(
        registry,
        config=MockWorkerConfig(0, 0, 0, 17, failure_stage=stage),  # type: ignore[arg-type]
    )
    registry.add("job-fail", "owner")
    await scheduler.submit(job_id="job-fail", owner_id="owner", token_id="kid")
    await scheduler.start()
    await scheduler.wait_idle(timeout=1)

    job = registry.jobs["job-fail"]
    assert job.state == "FAILED"
    assert job.error_code == expected_code
    assert registry.result("job-fail") == b""
    await scheduler.shutdown()


async def test_shutdown_cancel_stops_running_and_drops_waiting_jobs() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(
        registry,
        owner_limit=10,
        config=MockWorkerConfig(5, 0, 0, 64),
    )
    for index in range(3):
        registry.add(f"job-{index}", "owner")
        await scheduler.submit(job_id=f"job-{index}", owner_id="owner", token_id="kid")
    await scheduler.start()
    await asyncio.wait_for(registry.assigned_events["job-0"].wait(), timeout=1)

    await scheduler.shutdown(drain=False, timeout=1)
    snapshot = await scheduler.snapshot()

    assert snapshot.queue_depth == 0
    assert snapshot.running_count == 0
    assert all(worker.state is WorkerState.OFFLINE for worker in snapshot.workers)
    assert not any(job.state == "READY" for job in registry.jobs.values())
    with pytest.raises(SchedulerDrainingError):
        await scheduler.submit(job_id="new", owner_id="owner", token_id="kid")


async def test_shutdown_can_drain_all_admitted_work() -> None:
    registry = _FakeRegistry()
    scheduler = _make_scheduler(registry, worker_count=2, owner_limit=10)
    for index in range(5):
        registry.add(f"job-{index}", "owner")
        await scheduler.submit(job_id=f"job-{index}", owner_id="owner", token_id="kid")
    await scheduler.start()

    await scheduler.shutdown(drain=True, timeout=2)

    assert all(job.state == "READY" for job in registry.jobs.values())
    assert (await scheduler.snapshot()).running_count == 0


async def test_actual_result_limit_maps_to_result_too_large() -> None:
    class LimitedRegistry(_FakeRegistry):
        async def append_result_chunk(
            self,
            job_id: str,
            *,
            run_epoch: int,
            data: bytes,
        ) -> None:
            del data
            self._current(job_id, run_epoch)
            raise BufferLimitExceeded("configured result limit reached")

    registry = LimitedRegistry()
    scheduler = _make_scheduler(registry)
    registry.add("job-limit", "owner")
    await scheduler.submit(job_id="job-limit", owner_id="owner", token_id="kid")
    await scheduler.start()
    await scheduler.wait_idle(timeout=1)

    assert registry.jobs["job-limit"].state == "FAILED"
    assert registry.jobs["job-limit"].error_code == "RESULT_TOO_LARGE"
    await scheduler.shutdown()
