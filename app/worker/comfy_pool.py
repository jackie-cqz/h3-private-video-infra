"""Fixed worker-id to single-GPU Comfy executor routing.

The global FIFO scheduler owns admission and assigns ``comfy-worker-N``.  This
pool performs no balancing of its own: each id maps to exactly one executor,
whose client is pinned to loopback port ``8188 + N`` by application assembly.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.core.job_registry import RunLease
from app.core.scheduler import ScheduledJob, WorkerState
from app.worker.comfy_executor import ComfyWorkerExecutor


class ComfyExecutorPool:
    """Route scheduler work to an immutable, exact worker mapping."""

    def __init__(self, executors: Mapping[str, ComfyWorkerExecutor]) -> None:
        copied = dict(executors)
        expected = {f"comfy-worker-{index}" for index in range(len(copied))}
        if not copied or len(copied) > 4 or set(copied) != expected:
            raise ValueError("Comfy executor topology is invalid")
        if any(not isinstance(item, ComfyWorkerExecutor) for item in copied.values()):
            raise TypeError("Comfy executor topology is invalid")
        self._executors = copied

    @property
    def worker_ids(self) -> tuple[str, ...]:
        return tuple(self._executors)

    @property
    def executors(self) -> tuple[ComfyWorkerExecutor, ...]:
        return tuple(self._executors.values())

    def executor_for(self, worker_id: str) -> ComfyWorkerExecutor:
        try:
            return self._executors[worker_id]
        except KeyError:
            raise ValueError("Comfy worker id is invalid") from None

    def state_for(self, worker_id: str) -> WorkerState:
        return self.executor_for(worker_id).state

    async def mark_unavailable(self, worker_id: str) -> None:
        await self.executor_for(worker_id).mark_unavailable()

    async def execute(
        self,
        job: ScheduledJob,
        *,
        worker_id: str,
        lease: RunLease,
    ) -> None:
        await self.executor_for(worker_id).execute(
            job,
            worker_id=worker_id,
            lease=lease,
        )


__all__ = ["ComfyExecutorPool"]
