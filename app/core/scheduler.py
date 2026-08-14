"""Single-process FIFO scheduler for the private Gateway.

The scheduler owns queue ordering and admission counters.  Durable recovery is
intentionally absent: both the queue and every counter disappear with the
Gateway process.  Job state and content remain the responsibility of the
in-memory registry, accessed only through the narrow protocol below.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter, deque
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class SchedulerError(RuntimeError):
    """Admission error with a stable, content-free API error code."""

    code = "SCHEDULER_ERROR"


class QueueFullError(SchedulerError):
    code = "QUEUE_FULL"


class OwnerSubmissionLimitError(SchedulerError):
    code = "OWNER_SUBMISSION_LIMIT"


class SchedulerDrainingError(SchedulerError):
    code = "SERVICE_DRAINING"


class DuplicateSubmissionError(SchedulerError):
    code = "INVALID_STATE"


class WorkerState(StrEnum):
    STARTING = "STARTING"
    IDLE = "IDLE"
    BUSY = "BUSY"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"


@dataclass(frozen=True, slots=True)
class ScheduledJob:
    job_id: str
    owner_id: str
    token_id: str
    enqueue_token: str
    sequence: int


@dataclass(frozen=True, slots=True)
class QueueReceipt:
    job_id: str
    queue_position: int
    sequence: int
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class CancellationOutcome:
    queued_removed: bool
    running: bool
    worker_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerSnapshot:
    worker_id: str
    state: WorkerState
    job_id: str | None


@dataclass(frozen=True, slots=True)
class SchedulerSnapshot:
    accepting: bool
    queue_depth: int
    running_count: int
    largest_owner_submission_count: int
    largest_token_running_count: int
    workers: tuple[WorkerSnapshot, ...]


@dataclass(frozen=True, slots=True)
class SchedulerLimits:
    """Content-free effective admission limits for diagnostics and tests."""

    worker_count: int
    max_queue_size: int
    max_owner_submitted_jobs: int
    max_token_running_jobs: int


@runtime_checkable
class RegistrySubmission(Protocol):
    enqueue_token: str


@runtime_checkable
class RunLease(Protocol):
    run_epoch: int
    cancel_event: asyncio.Event


class SchedulerRegistry(Protocol):
    async def submit_job(
        self,
        owner_id: str,
        job_id: str,
        *,
        queue_seq: int | None = None,
    ) -> RegistrySubmission: ...

    async def assign_job(
        self,
        job_id: str,
        *,
        enqueue_token: str,
        worker_id: str,
    ) -> RunLease | None: ...

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> object: ...


class JobExecutor(Protocol):
    async def execute(
        self,
        job: ScheduledJob,
        *,
        worker_id: str,
        lease: RunLease,
    ) -> None: ...


class WorkerStateProvider(Protocol):
    def state_for(self, worker_id: str) -> WorkerState: ...


@dataclass(slots=True)
class _RunningJob:
    job: ScheduledJob
    worker_id: str
    local_cancel: asyncio.Event
    cancel_event: asyncio.Event | None = None


class Scheduler:
    """Bounded global FIFO with one coroutine per single-concurrency worker.

    A job at the head of the queue is never bypassed.  If its token has reached
    the running limit, later jobs wait as well; this preserves strict global
    FIFO instead of silently turning the token quota into priority reordering.
    """

    def __init__(
        self,
        registry: SchedulerRegistry,
        executor: JobExecutor,
        *,
        worker_count: int = 4,
        max_queue_size: int = 16,
        max_owner_submitted_jobs: int = 8,
        max_token_running_jobs: int = 4,
        worker_id_prefix: str = "mock-worker",
    ) -> None:
        for name, value in (
            ("worker_count", worker_count),
            ("max_queue_size", max_queue_size),
            ("max_owner_submitted_jobs", max_owner_submitted_jobs),
            ("max_token_running_jobs", max_token_running_jobs),
        ):
            if value < 1:
                raise ValueError(f"{name} must be positive")
        if not worker_id_prefix or any(character.isspace() for character in worker_id_prefix):
            raise ValueError("worker_id_prefix is invalid")

        self._registry = registry
        self._executor = executor
        self._worker_count = worker_count
        self._max_queue_size = max_queue_size
        self._max_owner_submitted_jobs = max_owner_submitted_jobs
        self._max_token_running_jobs = max_token_running_jobs
        self._limits = SchedulerLimits(
            worker_count=worker_count,
            max_queue_size=max_queue_size,
            max_owner_submitted_jobs=max_owner_submitted_jobs,
            max_token_running_jobs=max_token_running_jobs,
        )
        self._worker_ids = tuple(
            f"{worker_id_prefix}-{index}" for index in range(worker_count)
        )

        self._condition = asyncio.Condition()
        self._queue: deque[ScheduledJob] = deque()
        self._queued_by_id: dict[str, ScheduledJob] = {}
        self._running_by_id: dict[str, _RunningJob] = {}
        self._owner_submitted: Counter[str] = Counter()
        self._token_running: Counter[str] = Counter()
        self._worker_states: dict[str, WorkerState] = {
            worker_id: WorkerState.STARTING for worker_id in self._worker_ids
        }
        self._worker_jobs: dict[str, str | None] = {
            worker_id: None for worker_id in self._worker_ids
        }
        self._quarantined_workers: set[str] = set()
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._next_sequence = 1
        self._started = False
        self._accepting = True
        self._memory_admission_blocked = False
        self._stopping = False
        self._drain_on_stop = False

    @property
    def limits(self) -> SchedulerLimits:
        """Return the immutable, identity-free admission profile."""

        return self._limits

    async def start(self) -> None:
        """Start worker actors once; submissions may be queued before start."""

        async with self._condition:
            if self._started:
                return
            if self._stopping:
                raise SchedulerDrainingError("scheduler is stopping")
            self._started = True
            for worker_id in self._worker_ids:
                state = self._executor_state(worker_id)
                self._worker_states[worker_id] = state or WorkerState.IDLE
                task = asyncio.create_task(
                    self._worker_loop(worker_id),
                    name=f"h3-scheduler-{worker_id}",
                )
                self._worker_tasks.append(task)
            self._condition.notify_all()

    async def submit(
        self,
        *,
        job_id: str,
        owner_id: str,
        token_id: str,
    ) -> QueueReceipt:
        """Atomically admit, mark QUEUED in the registry, and enqueue a job."""

        if not job_id or not owner_id or not token_id:
            raise ValueError("scheduler identifiers must be non-empty")

        async with self._condition:
            if (
                not self._accepting
                or self._memory_admission_blocked
                or self._stopping
            ):
                raise SchedulerDrainingError("scheduler is not accepting jobs")
            self._assert_invariants_unlocked()

            existing = self._queued_by_id.get(job_id)
            if existing is not None:
                return QueueReceipt(
                    job_id=job_id,
                    queue_position=self._queue_position_unlocked(job_id),
                    sequence=existing.sequence,
                    replayed=True,
                )
            running = self._running_by_id.get(job_id)
            if running is not None:
                return QueueReceipt(
                    job_id=job_id,
                    queue_position=0,
                    sequence=running.job.sequence,
                    replayed=True,
                )

            if len(self._queue) >= self._max_queue_size:
                raise QueueFullError("queue capacity reached")
            if self._owner_submitted[owner_id] >= self._max_owner_submitted_jobs:
                raise OwnerSubmissionLimitError("owner submission capacity reached")

            sequence = self._next_sequence
            initial_position = len(self._queue) + 1
            submission = await self._registry.submit_job(
                owner_id,
                job_id,
                queue_seq=initial_position,
            )
            enqueue_token = submission.enqueue_token
            if not enqueue_token:
                raise RuntimeError("registry returned an invalid enqueue token")

            job = ScheduledJob(
                job_id=job_id,
                owner_id=owner_id,
                token_id=token_id,
                enqueue_token=enqueue_token,
                sequence=sequence,
            )
            self._next_sequence += 1
            self._queue.append(job)
            self._queued_by_id[job_id] = job
            self._owner_submitted[owner_id] += 1
            position = len(self._queue)
            self._assert_invariants_unlocked()
            self._condition.notify_all()
            return QueueReceipt(job_id=job_id, queue_position=position, sequence=sequence)

    async def cancel(self, job_id: str) -> CancellationOutcome:
        """Remove a queued job or signal a running job without changing state.

        The HTTP layer performs the authoritative registry deletion first.  A
        stale queue entry is also harmless because ``assign_job`` validates its
        enqueue token before granting a run lease.
        """

        async with self._condition:
            self._assert_invariants_unlocked()
            queued = self._queued_by_id.pop(job_id, None)
            if queued is not None:
                self._queue.remove(queued)
                self._decrement(self._owner_submitted, queued.owner_id)
                self._assert_invariants_unlocked()
                self._condition.notify_all()
                return CancellationOutcome(queued_removed=True, running=False)

            running = self._running_by_id.get(job_id)
            if running is None:
                return CancellationOutcome(queued_removed=False, running=False)
            running.local_cancel.set()
            if running.cancel_event is not None:
                running.cancel_event.set()
            self._assert_invariants_unlocked()
            self._condition.notify_all()
            return CancellationOutcome(
                queued_removed=False,
                running=True,
                worker_id=running.worker_id,
            )

    async def queue_position(self, job_id: str) -> int | None:
        async with self._condition:
            if job_id not in self._queued_by_id:
                return None
            return self._queue_position_unlocked(job_id)

    async def set_memory_admission(self, *, blocked: bool) -> None:
        """Stop/resume new submit admission without disturbing running work."""

        if not isinstance(blocked, bool):
            raise TypeError("memory admission state must be boolean")
        async with self._condition:
            self._memory_admission_blocked = blocked
            self._condition.notify_all()

    async def cancel_queued(self, job_id: str) -> bool:
        """Remove one still-queued job; never cancel an assigned run."""

        async with self._condition:
            queued = self._queued_by_id.pop(job_id, None)
            if queued is None:
                return False
            try:
                self._queue.remove(queued)
            except ValueError:
                raise RuntimeError("scheduler queue index invariant failed") from None
            self._decrement(self._owner_submitted, queued.owner_id)
            self._assert_invariants_unlocked()
            self._condition.notify_all()
            return True

    async def snapshot(self) -> SchedulerSnapshot:
        async with self._condition:
            self._assert_invariants_unlocked()
            workers = tuple(
                WorkerSnapshot(
                    worker_id=worker_id,
                    state=self._worker_states[worker_id],
                    job_id=self._worker_jobs[worker_id],
                )
                for worker_id in self._worker_ids
            )
            return SchedulerSnapshot(
                accepting=self._accepting and not self._memory_admission_blocked,
                queue_depth=len(self._queue),
                running_count=len(self._running_by_id),
                largest_owner_submission_count=max(
                    self._owner_submitted.values(), default=0
                ),
                largest_token_running_count=max(
                    self._token_running.values(), default=0
                ),
                workers=workers,
            )

    async def wait_idle(self, *, timeout: float | None = None) -> None:
        async def wait() -> None:
            async with self._condition:
                await self._condition.wait_for(
                    lambda: not self._queue and not self._running_by_id
                )

        waiter: Awaitable[None] = wait()
        if timeout is None:
            await waiter
        else:
            await asyncio.wait_for(waiter, timeout=timeout)

    async def sync_executor_state(
        self,
        worker_id: str | None = None,
    ) -> WorkerState | None:
        """Synchronise one/all executor-owned health states and wake actors."""

        if worker_id is not None and worker_id not in self._worker_states:
            raise ValueError("worker id is invalid")
        worker_ids = (worker_id,) if worker_id is not None else self._worker_ids
        synchronized: WorkerState | None = None
        async with self._condition:
            for candidate in worker_ids:
                state = self._executor_state(candidate)
                if (
                    candidate in self._quarantined_workers
                    and state is WorkerState.IDLE
                    and self._worker_jobs[candidate] is None
                ):
                    self._quarantined_workers.discard(candidate)
                if state is not None and self._worker_jobs[candidate] is None:
                    self._worker_states[candidate] = state
                    synchronized = state
            self._condition.notify_all()
        return synchronized

    async def shutdown(
        self,
        *,
        drain: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Stop actors, optionally draining; the default cancels in-memory work."""

        async with self._condition:
            self._accepting = False
            self._stopping = True
            self._drain_on_stop = drain

            if not drain:
                while self._queue:
                    queued = self._queue.popleft()
                    self._queued_by_id.pop(queued.job_id, None)
                    self._decrement(self._owner_submitted, queued.owner_id)
                for running in self._running_by_id.values():
                    running.local_cancel.set()
                    if running.cancel_event is not None:
                        running.cancel_event.set()
            self._assert_invariants_unlocked()
            self._condition.notify_all()
            tasks = tuple(self._worker_tasks)

        if tasks:
            gather = asyncio.gather(*tasks, return_exceptions=True)
            try:
                if timeout is None:
                    await gather
                else:
                    await asyncio.wait_for(gather, timeout=timeout)
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        async with self._condition:
            for worker_id in self._worker_ids:
                self._worker_states[worker_id] = WorkerState.OFFLINE
                self._worker_jobs[worker_id] = None
            self._worker_tasks.clear()
            self._condition.notify_all()

    async def _worker_loop(self, worker_id: str) -> None:
        try:
            while True:
                running = await self._take_next(worker_id)
                if running is None:
                    return

                lease: RunLease | None = None
                try:
                    lease = await self._registry.assign_job(
                        running.job.job_id,
                        enqueue_token=running.job.enqueue_token,
                        worker_id=worker_id,
                    )
                    if lease is None:
                        continue

                    async with self._condition:
                        current = self._running_by_id.get(running.job.job_id)
                        if current is not running:
                            lease.cancel_event.set()
                            continue
                        # Retain only the cancellation primitive.  RunLease
                        # also carries the Prompt and parameters and must not
                        # remain reachable from scheduler state.
                        running.cancel_event = lease.cancel_event
                        if running.local_cancel.is_set():
                            lease.cancel_event.set()

                    if not lease.cancel_event.is_set():
                        await self._executor.execute(
                            running.job,
                            worker_id=worker_id,
                            lease=lease,
                        )
                except asyncio.CancelledError:
                    if lease is not None:
                        lease.cancel_event.set()
                    raise
                except Exception:
                    if lease is not None:
                        lease.cancel_event.set()
                    try:
                        await self._registry.fail_job(
                            running.job.job_id,
                            run_epoch=lease.run_epoch if lease is not None else None,
                            error_code="WORKER_UNAVAILABLE",
                        )
                    except Exception:
                        pass
                    await self._quarantine_worker(worker_id)
                finally:
                    lease = None
                    running.cancel_event = None
                    await self._release(running)
        finally:
            async with self._condition:
                self._worker_states[worker_id] = WorkerState.OFFLINE
                self._worker_jobs[worker_id] = None
                self._condition.notify_all()

    async def _take_next(self, worker_id: str) -> _RunningJob | None:
        async with self._condition:
            while True:
                executor_state = self._executor_state(worker_id)
                if worker_id in self._quarantined_workers:
                    self._worker_states[worker_id] = (
                        executor_state
                        if isinstance(executor_state, WorkerState)
                        and executor_state is not WorkerState.IDLE
                        else WorkerState.OFFLINE
                    )
                    if self._stopping:
                        return None
                    await self._condition.wait()
                    continue
                if isinstance(executor_state, WorkerState) and executor_state not in {
                    WorkerState.IDLE,
                }:
                    self._worker_states[worker_id] = executor_state
                    if self._stopping:
                        return None
                    await self._condition.wait()
                    continue
                if self._queue:
                    head = self._queue[0]
                    if self._token_running[head.token_id] < self._max_token_running_jobs:
                        job = self._queue.popleft()
                        self._queued_by_id.pop(job.job_id, None)
                        running = _RunningJob(
                            job=job,
                            worker_id=worker_id,
                            local_cancel=asyncio.Event(),
                        )
                        self._running_by_id[job.job_id] = running
                        self._token_running[job.token_id] += 1
                        self._worker_states[worker_id] = WorkerState.BUSY
                        self._worker_jobs[worker_id] = job.job_id
                        self._assert_invariants_unlocked()
                        self._condition.notify_all()
                        return running

                if self._stopping:
                    if not self._drain_on_stop or not self._queue:
                        return None
                await self._condition.wait()

    async def _release(self, running: _RunningJob) -> None:
        async with self._condition:
            current = self._running_by_id.get(running.job.job_id)
            if current is not running:
                return
            self._running_by_id.pop(running.job.job_id, None)
            self._decrement(self._owner_submitted, running.job.owner_id)
            self._decrement(self._token_running, running.job.token_id)
            self._worker_jobs[running.worker_id] = None
            executor_state = self._executor_state(running.worker_id)
            self._worker_states[running.worker_id] = (
                WorkerState.OFFLINE
                if running.worker_id in self._quarantined_workers
                or (
                    self._stopping
                    and (not self._drain_on_stop or not self._queue)
                )
                else (
                    executor_state
                    if isinstance(executor_state, WorkerState)
                    else WorkerState.IDLE
                )
            )
            self._assert_invariants_unlocked()
            self._condition.notify_all()

    async def _quarantine_worker(self, worker_id: str) -> None:
        marker = getattr(self._executor, "mark_unavailable", None)
        if callable(marker):
            try:
                outcome = marker(worker_id)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception:
                pass
        async with self._condition:
            self._quarantined_workers.add(worker_id)
            self._worker_states[worker_id] = WorkerState.OFFLINE
            self._condition.notify_all()

    def _executor_state(self, worker_id: str) -> WorkerState | None:
        state_for = getattr(self._executor, "state_for", None)
        if callable(state_for):
            state = state_for(worker_id)
        else:
            state = getattr(self._executor, "state", None)
        return state if isinstance(state, WorkerState) else None

    def _queue_position_unlocked(self, job_id: str) -> int:
        for index, queued in enumerate(self._queue, start=1):
            if queued.job_id == job_id:
                return index
        raise RuntimeError("queue index is inconsistent")

    def _assert_invariants_unlocked(self) -> None:
        """Fail closed if admission accounting ever diverges.

        The queue is deliberately tiny (at most 16), so recomputing the
        counters at every mutation is cheap and turns concurrency regressions
        into immediate, deterministic failures instead of silent over-admit.
        No owner, Token, or job identifiers are included in exceptions.
        """

        if len(self._queue) > self._max_queue_size:
            raise RuntimeError("scheduler queue invariant failed")
        if len(self._running_by_id) > self._worker_count:
            raise RuntimeError("scheduler worker invariant failed")
        if len(self._queue) != len(self._queued_by_id):
            raise RuntimeError("scheduler queue index invariant failed")
        if any(
            self._queued_by_id.get(job.job_id) is not job for job in self._queue
        ):
            raise RuntimeError("scheduler queue index invariant failed")

        expected_owner_submitted: Counter[str] = Counter(
            job.owner_id for job in self._queue
        )
        expected_owner_submitted.update(
            running.job.owner_id for running in self._running_by_id.values()
        )
        if expected_owner_submitted != self._owner_submitted or any(
            count > self._max_owner_submitted_jobs
            for count in self._owner_submitted.values()
        ):
            raise RuntimeError("scheduler owner quota invariant failed")

        expected_token_running: Counter[str] = Counter(
            running.job.token_id for running in self._running_by_id.values()
        )
        if expected_token_running != self._token_running or any(
            count > self._max_token_running_jobs
            for count in self._token_running.values()
        ):
            raise RuntimeError("scheduler token quota invariant failed")

        expected_worker_jobs = {worker_id: None for worker_id in self._worker_ids}
        for running in self._running_by_id.values():
            if expected_worker_jobs[running.worker_id] is not None:
                raise RuntimeError("scheduler worker concurrency invariant failed")
            expected_worker_jobs[running.worker_id] = running.job.job_id
        if expected_worker_jobs != self._worker_jobs:
            raise RuntimeError("scheduler worker assignment invariant failed")

    @staticmethod
    def _decrement(counter: Counter[str], key: str) -> None:
        counter[key] -= 1
        if counter[key] <= 0:
            counter.pop(key, None)


__all__ = [
    "CancellationOutcome",
    "DuplicateSubmissionError",
    "JobExecutor",
    "OwnerSubmissionLimitError",
    "QueueFullError",
    "QueueReceipt",
    "RunLease",
    "ScheduledJob",
    "Scheduler",
    "SchedulerDrainingError",
    "SchedulerError",
    "SchedulerRegistry",
    "SchedulerLimits",
    "SchedulerSnapshot",
    "WorkerSnapshot",
    "WorkerStateProvider",
    "WorkerState",
]
