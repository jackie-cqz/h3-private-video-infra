from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass

import pytest

from app.core.scheduler import (
    OwnerSubmissionLimitError,
    QueueFullError,
    QueueReceipt,
    ScheduledJob,
    Scheduler,
)


@dataclass(frozen=True, slots=True)
class _Submission:
    enqueue_token: str


@dataclass(frozen=True, slots=True)
class _Lease:
    run_epoch: int
    cancel_event: asyncio.Event


class _Registry:
    def __init__(self) -> None:
        self.assignment_order: list[int] = []
        self.assignment_count: Counter[str] = Counter()

    async def submit_job(
        self,
        owner_id: str,
        job_id: str,
        *,
        queue_seq: int | None = None,
    ) -> _Submission:
        del owner_id, queue_seq
        return _Submission(f"enqueue-{job_id}")

    async def assign_job(
        self,
        job_id: str,
        *,
        enqueue_token: str,
        worker_id: str,
    ) -> _Lease:
        del worker_id
        assert enqueue_token == f"enqueue-{job_id}"
        self.assignment_count[job_id] += 1
        self.assignment_order.append(int(job_id.split("-")[-1]))
        return _Lease(1, asyncio.Event())


class _BlockingExecutor:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Condition()
        self.started_jobs: list[tuple[int, str, str]] = []
        self.active_by_worker: Counter[str] = Counter()
        self.active_by_token: Counter[str] = Counter()
        self.peak_by_worker: Counter[str] = Counter()
        self.peak_by_token: Counter[str] = Counter()

    async def execute(
        self,
        job: ScheduledJob,
        *,
        worker_id: str,
        lease: _Lease,
    ) -> None:
        del lease
        self.active_by_worker[worker_id] += 1
        self.active_by_token[job.token_id] += 1
        self.peak_by_worker[worker_id] = max(
            self.peak_by_worker[worker_id], self.active_by_worker[worker_id]
        )
        self.peak_by_token[job.token_id] = max(
            self.peak_by_token[job.token_id], self.active_by_token[job.token_id]
        )
        async with self.started:
            self.started_jobs.append((job.sequence, worker_id, job.token_id))
            self.started.notify_all()
        try:
            await self.release.wait()
        finally:
            self.active_by_worker[worker_id] -= 1
            self.active_by_token[job.token_id] -= 1

    async def wait_started(self, count: int) -> None:
        async with self.started:
            await asyncio.wait_for(
                self.started.wait_for(lambda: len(self.started_jobs) >= count),
                timeout=2,
            )


def _scheduler(
    registry: _Registry,
    executor: _BlockingExecutor,
    *,
    owner_limit: int = 8,
    token_limit: int = 4,
) -> Scheduler:
    return Scheduler(
        registry,
        executor,
        worker_count=4,
        max_queue_size=16,
        max_owner_submitted_jobs=owner_limit,
        max_token_running_jobs=token_limit,
        worker_id_prefix="comfy-worker",
    )


async def test_four_running_plus_sixteen_waiting_preserves_fifo_and_caps() -> None:
    registry = _Registry()
    executor = _BlockingExecutor()
    scheduler = _scheduler(registry, executor)

    for index in range(4):
        receipt = await scheduler.submit(
            job_id=f"job-{index}",
            owner_id=f"owner-{index}",
            token_id="shared-token",
        )
        assert receipt.sequence == index + 1
    await scheduler.start()
    await executor.wait_started(4)

    for index in range(4, 20):
        receipt = await scheduler.submit(
            job_id=f"job-{index}",
            owner_id=f"owner-{index}",
            token_id="shared-token",
        )
        assert receipt.queue_position == index - 3
        assert receipt.sequence == index + 1

    with pytest.raises(QueueFullError):
        await scheduler.submit(
            job_id="job-20",
            owner_id="owner-20",
            token_id="other-token",
        )

    snapshot = await scheduler.snapshot()
    assert snapshot.queue_depth == 16
    assert snapshot.running_count == 4
    assert snapshot.largest_owner_submission_count == 1
    assert snapshot.largest_token_running_count == 4
    assert scheduler.limits.worker_count == 4
    assert scheduler.limits.max_queue_size == 16
    assert scheduler.limits.max_owner_submitted_jobs == 8
    assert scheduler.limits.max_token_running_jobs == 4
    assert all(count == 1 for count in executor.peak_by_worker.values())
    assert executor.peak_by_token == {"shared-token": 4}

    executor.release.set()
    await scheduler.wait_idle(timeout=2)
    assert registry.assignment_order == list(range(20))
    assert set(registry.assignment_count.values()) == {1}
    assert set(executor.peak_by_worker) == {
        "comfy-worker-0",
        "comfy-worker-1",
        "comfy-worker-2",
        "comfy-worker-3",
    }
    await scheduler.shutdown()


async def test_owner_limit_counts_running_and_queued_but_is_owner_scoped() -> None:
    registry = _Registry()
    executor = _BlockingExecutor()
    scheduler = _scheduler(registry, executor)

    for index in range(8):
        await scheduler.submit(
            job_id=f"job-{index}", owner_id="owner-a", token_id="token-a"
        )
    await scheduler.start()
    await executor.wait_started(4)

    with pytest.raises(OwnerSubmissionLimitError):
        await scheduler.submit(
            job_id="job-8", owner_id="owner-a", token_id="token-b"
        )
    receipt = await scheduler.submit(
        job_id="job-9", owner_id="owner-b", token_id="token-b"
    )
    assert receipt.queue_position == 5
    snapshot = await scheduler.snapshot()
    assert snapshot.largest_owner_submission_count == 8

    executor.release.set()
    await scheduler.wait_idle(timeout=2)
    await scheduler.shutdown()


async def test_token_cap_blocks_the_fifo_head_without_bypassing_it() -> None:
    registry = _Registry()
    executor = _BlockingExecutor()
    scheduler = _scheduler(registry, executor, token_limit=2)
    tokens = ("token-a", "token-a", "token-a", "token-b")
    for index, token in enumerate(tokens):
        await scheduler.submit(
            job_id=f"job-{index}", owner_id=f"owner-{index}", token_id=token
        )

    await scheduler.start()
    await executor.wait_started(2)
    await asyncio.sleep(0)
    snapshot = await scheduler.snapshot()
    assert snapshot.running_count == 2
    assert snapshot.queue_depth == 2
    assert [item[0] for item in executor.started_jobs] == [1, 2]
    assert snapshot.largest_token_running_count == 2

    executor.release.set()
    await scheduler.wait_idle(timeout=2)
    assert registry.assignment_order == [0, 1, 2, 3]
    assert executor.peak_by_token["token-a"] == 2
    await scheduler.shutdown()


async def test_duplicate_submit_never_consumes_a_second_owner_slot() -> None:
    registry = _Registry()
    executor = _BlockingExecutor()
    scheduler = _scheduler(registry, executor, owner_limit=1)
    first = await scheduler.submit(
        job_id="job-0", owner_id="owner-a", token_id="token-a"
    )
    queued_replay = await scheduler.submit(
        job_id="job-0", owner_id="owner-a", token_id="token-a"
    )
    assert queued_replay.replayed is True
    assert queued_replay.sequence == first.sequence

    await scheduler.start()
    await executor.wait_started(1)
    running_replay = await scheduler.submit(
        job_id="job-0", owner_id="owner-a", token_id="token-a"
    )
    assert running_replay.replayed is True
    assert running_replay.queue_position == 0
    with pytest.raises(OwnerSubmissionLimitError):
        await scheduler.submit(
            job_id="job-1", owner_id="owner-a", token_id="token-b"
        )

    executor.release.set()
    await scheduler.wait_idle(timeout=2)
    assert registry.assignment_count == {"job-0": 1}
    await scheduler.shutdown()


async def test_concurrent_submission_never_over_admits_the_waiting_queue() -> None:
    registry = _Registry()
    executor = _BlockingExecutor()
    scheduler = _scheduler(registry, executor)

    outcomes = await asyncio.gather(
        *(
            scheduler.submit(
                job_id=f"job-{index}",
                owner_id=f"owner-{index}",
                token_id=f"token-{index}",
            )
            for index in range(24)
        ),
        return_exceptions=True,
    )
    receipts = [item for item in outcomes if isinstance(item, QueueReceipt)]
    failures = [item for item in outcomes if isinstance(item, QueueFullError)]
    assert len(receipts) == 16
    assert len(failures) == 8
    assert [receipt.sequence for receipt in receipts] == list(range(1, 17))
    assert [receipt.queue_position for receipt in receipts] == list(range(1, 17))
    assert (await scheduler.snapshot()).queue_depth == 16
    await scheduler.shutdown()
