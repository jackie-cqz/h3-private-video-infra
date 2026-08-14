from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.core.scheduler import ScheduledJob, WorkerState
from app.worker.comfy_executor import ComfyWorkerExecutor
from app.worker.comfy_pool import ComfyExecutorPool


class _Executor(ComfyWorkerExecutor):
    def __init__(self, state: WorkerState = WorkerState.IDLE) -> None:
        self._test_state = state
        self.calls: list[tuple[str, str, object]] = []

    @property
    def state(self) -> WorkerState:
        return self._test_state

    async def execute(self, job, *, worker_id: str, lease) -> None:
        self.calls.append((job.job_id, worker_id, lease))

    async def mark_unavailable(self) -> None:
        self._test_state = WorkerState.OFFLINE


@dataclass
class _Lease:
    marker: str = "lease"


async def test_pool_routes_each_worker_id_to_exactly_one_executor() -> None:
    executors = {_id: _Executor() for _id in (f"comfy-worker-{i}" for i in range(4))}
    pool = ComfyExecutorPool(executors)
    job = ScheduledJob("job", "owner", "kid", "enqueue", 1)
    lease = _Lease()

    await pool.execute(job, worker_id="comfy-worker-2", lease=lease)  # type: ignore[arg-type]

    assert pool.worker_ids == tuple(f"comfy-worker-{i}" for i in range(4))
    assert executors["comfy-worker-2"].calls == [("job", "comfy-worker-2", lease)]
    assert all(
        not executor.calls
        for worker_id, executor in executors.items()
        if worker_id != "comfy-worker-2"
    )

    await pool.mark_unavailable("comfy-worker-2")
    assert pool.state_for("comfy-worker-2") is WorkerState.OFFLINE
    assert pool.state_for("comfy-worker-1") is WorkerState.IDLE


def test_pool_reports_per_worker_health_and_rejects_topology_drift() -> None:
    executors = {
        "comfy-worker-0": _Executor(WorkerState.DEGRADED),
        "comfy-worker-1": _Executor(WorkerState.IDLE),
    }
    pool = ComfyExecutorPool(executors)

    assert pool.state_for("comfy-worker-0") is WorkerState.DEGRADED
    assert pool.state_for("comfy-worker-1") is WorkerState.IDLE
    with pytest.raises(ValueError, match="worker id"):
        pool.state_for("comfy-worker-9")
    with pytest.raises(ValueError, match="topology"):
        ComfyExecutorPool({"comfy-worker-1": _Executor()})
    with pytest.raises(ValueError, match="topology"):
        ComfyExecutorPool(
            {f"comfy-worker-{index}": _Executor() for index in range(5)}
        )
