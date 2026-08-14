from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from app.comfy.client import (
    ComfyClientError,
    ComfyErrorCode,
    ComfyHistoryState,
    ComfyProgressEvent,
    ComfySystemStats,
    ProgressKind,
    ProgressStage,
)
from app.comfy.workflow_compiler import (
    REQUIRED_NODE_TYPES,
    PrivateCallbackToken,
    T2VWorkflowCompiler,
)
from app.comfy.i2v_workflow_compiler import (
    I2V_REQUIRED_NODE_TYPES,
    I2VWorkflowCompiler,
)
from app.core.job_registry import InvalidJobState, JobRegistry, JobState, RunLease
from app.core.scheduler import ScheduledJob, WorkerState
from app.worker.callback_server import (
    CallbackTerminal,
    CallbackTerminalKind,
)
from app.worker.comfy_executor import ComfyWorkerExecutor
from app.worker.asset_server import PrivateAssetToken


@dataclass
class FakeRegistry:
    calls: list[tuple[object, ...]] = field(default_factory=list)
    cancelled: bool = False
    reject_progress: bool = False

    async def update_progress(
        self,
        job_id: str,
        *,
        run_epoch: int,
        stage: str,
        percent: int,
    ) -> None:
        if self.reject_progress:
            raise InvalidJobState("encoding callback already advanced the run")
        self.calls.append(("progress", job_id, run_epoch, stage, percent))

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> None:
        self.calls.append(("fail", job_id, run_epoch, error_code))

    async def is_run_cancelled(self, job_id: str, *, run_epoch: int) -> bool:
        self.calls.append(("cancel-check", job_id, run_epoch))
        return self.cancelled


class FakeBroker:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.registered = asyncio.Event()
        self.terminal_ready = asyncio.Event()
        self.terminal = CallbackTerminal(CallbackTerminalKind.COMPLETE)
        self.token: PrivateCallbackToken | None = None
        self.raise_unregister = False
        self.committed = False
        self.commit_requires_clean_history = False
        self.client: FakeClient | None = None
        self.raise_commit = False

    async def register(
        self,
        token: PrivateCallbackToken,
        *,
        job_id: str,
        run_epoch: int,
    ) -> None:
        self.token = token
        self.calls.append(("register", job_id, run_epoch))
        self.registered.set()

    async def wait_terminal(
        self,
        token: PrivateCallbackToken,
        *,
        timeout_seconds: float | None = None,
    ) -> CallbackTerminal:
        assert token is self.token
        self.calls.append(("wait", timeout_seconds))
        if timeout_seconds is None:
            await self.terminal_ready.wait()
        else:
            async with asyncio.timeout(timeout_seconds):
                await self.terminal_ready.wait()
        return self.terminal

    async def unregister(self, token: PrivateCallbackToken) -> None:
        assert token is self.token
        self.calls.append(("unregister",))
        if self.raise_unregister:
            raise RuntimeError("private callback token must not escape")

    async def commit(self, token: PrivateCallbackToken) -> None:
        assert token is self.token
        if self.commit_requires_clean_history:
            assert self.client is not None
            assert ("history", self.client.prompt_id) in self.client.calls
            assert ("history-clear",) in self.client.calls
            assert any(call[0] == "free" for call in self.client.calls)
        self.calls.append(("commit",))
        if self.raise_commit:
            raise RuntimeError("commit failed")
        self.committed = True


class FakeAssetBroker:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.buffer: bytearray | None = None
        self.token: PrivateAssetToken | None = None

    async def register(
        self,
        token: PrivateAssetToken,
        buffer: bytearray,
        *,
        job_id: str,
        run_epoch: int,
        worker_id: str,
        asset_role: str,
    ) -> None:
        self.token = token
        self.buffer = buffer
        self.calls.append(("register", job_id, run_epoch, worker_id, asset_role))

    async def unregister(self, token: PrivateAssetToken) -> None:
        assert token is self.token
        self.calls.append(("unregister",))
        if self.buffer is not None:
            self.buffer[:] = b"\x00" * len(self.buffer)
            self.buffer.clear()


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.events: list[ComfyProgressEvent] = []
        self.progress_started = asyncio.Event()
        self.progress_release = asyncio.Event()
        self.hold_progress = False
        self.queue_error: Exception | None = None
        self.stats_error: Exception | None = None
        self.stats = ComfySystemStats(
            device_count=1,
            cuda_device_count=1,
            total_vram_bytes=80_000,
            free_vram_bytes=60_000,
        )
        self.prompt_id = "comfy-prompt-1"
        self.history_states: list[ComfyHistoryState] = [ComfyHistoryState.SUCCESS]
        self.queue_running = 0
        self.queue_pending = 0

    async def queue_prompt(
        self,
        workflow: dict[str, Any],
        *,
        prompt_id: str | None = None,
    ) -> object:
        assert isinstance(prompt_id, str) and prompt_id
        self.prompt_id = prompt_id
        # Model the real transport: it writes the JSON and does not retain the
        # caller's workflow mapping after the await completes.
        self.calls.append(("queue", prompt_id))
        if self.queue_error is not None:
            raise self.queue_error
        return SimpleNamespace(prompt_id=self.prompt_id, queue_number=0)

    async def interrupt(self) -> None:
        self.calls.append(("interrupt",))

    async def delete_history(self, prompt_id: str) -> None:
        self.calls.append(("history", prompt_id))

    async def clear_history(self) -> None:
        self.calls.append(("history-clear",))

    async def clear_pending_queue(self) -> None:
        self.calls.append(("queue-clear",))
        self.queue_pending = 0

    async def queue_counts(self) -> object:
        self.calls.append(("queue-counts",))
        return SimpleNamespace(
            running=self.queue_running,
            pending=self.queue_pending,
        )

    async def history_state(self, prompt_id: str) -> ComfyHistoryState:
        self.calls.append(("history-state", prompt_id))
        if len(self.history_states) > 1:
            return self.history_states.pop(0)
        return self.history_states[0]

    async def free_memory(
        self,
        *,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> None:
        self.calls.append(("free", unload_models, free_memory))

    async def system_stats(self) -> ComfySystemStats:
        self.calls.append(("stats",))
        if self.stats_error is not None:
            raise self.stats_error
        return self.stats

    async def progress_events(
        self,
        prompt_id: str,
        *,
        stage_by_node: dict[str, ProgressStage] | None = None,
    ):
        self.calls.append(("ws", prompt_id, stage_by_node))
        self.progress_started.set()
        for event in self.events:
            yield event
        if self.hold_progress:
            await self.progress_release.wait()


def _compiler() -> T2VWorkflowCompiler:
    return T2VWorkflowCompiler(available_node_types=REQUIRED_NODE_TYPES)


def _i2v_compiler() -> I2VWorkflowCompiler:
    return I2VWorkflowCompiler(available_node_types=I2V_REQUIRED_NODE_TYPES)


def _lease(
    *,
    epoch: int = 3,
    mode: str = "t2v",
    prompt: str = "雨夜中穿过霓虹街道的机器人",
    assets: dict[str, bytearray] | None = None,
) -> RunLease:
    return RunLease(
        run_epoch=epoch,
        cancel_event=asyncio.Event(),
        mode=mode,
        prompt=prompt,
        params=MappingProxyType(
            {
                "width": 768,
                "height": 768,
                "duration_seconds": 5,
                "steps": 20,
                "seed": 42,
                "audio": True,
            }
        ),
        assets={} if assets is None else assets,
    )


def _job(job_id: str = "job-1") -> ScheduledJob:
    return ScheduledJob(
        job_id=job_id,
        owner_id="owner-1",
        token_id="credential-1",
        enqueue_token="enqueue-1",
        sequence=1,
    )


async def _wait_until(predicate: Any, timeout: float = 1.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0)


async def test_i2v_registers_one_time_asset_compiles_private_graph_and_wipes() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    broker = FakeBroker()
    broker.terminal_ready.set()
    asset_broker = FakeAssetBroker()
    source = bytearray(b"private-image-canary")
    lease = _lease(mode="i2v", assets={"input_image": source})
    executor = ComfyWorkerExecutor(
        registry,
        _compiler(),
        client,
        broker,
        i2v_compiler=_i2v_compiler(),
        asset_broker=asset_broker,
    )

    await executor.execute(_job(), worker_id="worker-0", lease=lease)

    assert asset_broker.calls[0][0] == "register"
    assert asset_broker.calls[-1] == ("unregister",)
    assert source == bytearray()
    assert lease.assets == {}
    assert lease.prompt == ""
    assert broker.committed
    assert executor.state is WorkerState.IDLE


async def test_ws_success_cannot_finish_job_before_authenticated_callback() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.events = [
        ComfyProgressEvent(
            ProgressKind.PROGRESS,
            ProgressStage.INFERENCE,
            percent=50,
        ),
        ComfyProgressEvent(
            ProgressKind.PROGRESS,
            ProgressStage.VAE_DECODE,
            percent=95,
        ),
        ComfyProgressEvent(
            ProgressKind.COMPLETED,
            ProgressStage.COMPLETE,
            percent=100,
        ),
    ]
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    broker.commit_requires_clean_history = True
    broker.client = client
    lease = _lease()

    task = asyncio.create_task(
        executor.execute(_job(), worker_id="comfy-worker-0", lease=lease)
    )
    await broker.registered.wait()
    await client.progress_started.wait()
    await _wait_until(
        lambda: any(call[0] == "progress" for call in registry.calls)
    )

    assert task.done() is False
    assert executor.state is WorkerState.BUSY
    # The executor has no complete_result method in its Registry protocol; the
    # callback broker is the only component allowed to publish READY.
    assert not any(call[0] == "complete" for call in registry.calls)

    broker.terminal_ready.set()
    await asyncio.wait_for(task, timeout=1)

    assert ("progress", "job-1", 3, "inference", 34) in registry.calls
    assert ("progress", "job-1", 3, "vae_decode", 78) in registry.calls
    assert not any(call[0] == "fail" for call in registry.calls)
    assert ("history", client.prompt_id) in client.calls
    assert ("free", False, True) in client.calls
    assert ("commit",) in broker.calls
    assert broker.calls[-1] == ("unregister",)
    assert executor.state is WorkerState.IDLE


async def test_callback_complete_waits_for_comfy_post_history_boundary() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    broker = FakeBroker()
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    broker.commit_requires_clean_history = True
    broker.client = client

    task = asyncio.create_task(
        executor.execute(_job(), worker_id="worker-0", lease=_lease())
    )
    await broker.registered.wait()
    await client.progress_started.wait()
    await asyncio.sleep(0)

    assert not broker.committed
    assert not any(call[0] == "history" for call in client.calls)

    client.progress_release.set()
    await asyncio.wait_for(task, timeout=1)

    assert broker.committed
    assert ("history", client.prompt_id) in client.calls


async def test_callback_complete_with_error_history_is_never_committed() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.history_states = [ComfyHistoryState.ERROR]
    broker = FakeBroker()
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="worker-0", lease=_lease())

    assert not broker.committed
    assert ("commit",) not in broker.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.DEGRADED


async def test_real_registry_complete_is_not_misclassified_as_cancellation() -> None:
    registry = JobRegistry(max_result_bytes=1024)
    created = await registry.create_job(
        "owner",
        mode="t2v",
        prompt="private prompt",
        params={
            "width": 768,
            "height": 768,
            "duration_seconds": 5,
            "steps": 20,
            "seed": 42,
            "audio": False,
        },
    )
    submission = await registry.submit_job("owner", created.job.job_id, queue_seq=1)
    lease = await registry.assign_job(
        created.job.job_id,
        enqueue_token=submission.enqueue_token,
        worker_id="worker-0",
    )
    assert lease is not None

    class RegistryBackedBroker(FakeBroker):
        async def wait_terminal(
            self,
            token: PrivateCallbackToken,
            *,
            timeout_seconds: float | None = None,
        ) -> CallbackTerminal:
            del timeout_seconds
            assert token is self.token
            await registry.mark_encoding(
                created.job.job_id, run_epoch=lease.run_epoch
            )
            await registry.append_result_chunk(
                created.job.job_id,
                run_epoch=lease.run_epoch,
                data=b"fmp4",
            )
            return CallbackTerminal(CallbackTerminalKind.COMPLETE)

        async def commit(self, token: PrivateCallbackToken) -> None:
            assert token is self.token
            await registry.complete_result(
                created.job.job_id,
                run_epoch=lease.run_epoch,
                metadata={"fps": 24, "container": "mp4", "video_codec": "h264"},
            )
            self.committed = True

    client = FakeClient()
    broker = RegistryBackedBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    job = ScheduledJob(
        job_id=created.job.job_id,
        owner_id="owner",
        token_id="token",
        enqueue_token=submission.enqueue_token,
        sequence=1,
    )

    await executor.execute(job, worker_id="worker-0", lease=lease)

    snapshot = await registry.get_owned("owner", created.job.job_id)
    assert snapshot.state is JobState.READY
    assert snapshot.result is not None and snapshot.result.size == 4
    assert ("interrupt",) not in client.calls
    assert executor.state is WorkerState.IDLE
    await registry.shutdown()


async def test_late_ws_progress_after_encoding_callback_is_ignored() -> None:
    registry = FakeRegistry(reject_progress=True)
    client = FakeClient()
    client.events = [
        ComfyProgressEvent(
            ProgressKind.PROGRESS,
            ProgressStage.VAE_DECODE,
            percent=100,
        )
    ]
    broker = FakeBroker()
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="worker-0", lease=_lease())

    assert not any(call[0] == "fail" for call in registry.calls)
    assert ("history", client.prompt_id) in client.calls
    assert ("history-clear",) in client.calls
    assert executor.state is WorkerState.IDLE


async def test_running_cancellation_interrupts_and_cleans_every_capability() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    lease = _lease()

    task = asyncio.create_task(
        executor.execute(_job(), worker_id="comfy-worker-0", lease=lease)
    )
    await client.progress_started.wait()
    lease.cancel_event.set()
    await asyncio.wait_for(task, timeout=1)

    action_names = [call[0] for call in client.calls]
    assert "interrupt" in action_names
    assert "history" in action_names
    assert "free" in action_names
    assert broker.calls[-1] == ("unregister",)
    assert not any(call[0] == "fail" for call in registry.calls)
    assert executor.state is WorkerState.IDLE


async def test_executor_task_cancellation_still_interrupts_and_cleans() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    lease = _lease()
    task = asyncio.create_task(
        executor.execute(_job(), worker_id="comfy-worker-0", lease=lease)
    )
    await client.progress_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert lease.cancel_event.is_set()
    assert ("interrupt",) in client.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert broker.calls[-1] == ("unregister",)
    assert executor.state is WorkerState.IDLE


async def test_callback_abort_maps_stable_error_and_releases_memory() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.events = [
        ComfyProgressEvent(
            ProgressKind.ERROR,
            ProgressStage.INFERENCE,
            error_code="GENERATION_FAILED",
        )
    ]
    broker = FakeBroker()
    broker.terminal = CallbackTerminal(
        CallbackTerminalKind.ABORTED,
        "ENCODING_FAILED",
    )
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("fail", "job-1", 3, "ENCODING_FAILED") in registry.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.DEGRADED


async def test_gpu_oom_quarantines_worker_and_cleans_partial_run() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    broker = FakeBroker()
    broker.terminal = CallbackTerminal(CallbackTerminalKind.ABORTED, "GPU_OOM")
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("fail", "job-1", 3, "GPU_OOM") in registry.calls
    assert ("interrupt",) in client.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.DEGRADED


async def test_ws_error_interrupts_and_history_is_deleted() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.events = [
        ComfyProgressEvent(
            ProgressKind.ERROR,
            ProgressStage.INFERENCE,
            error_code="GENERATION_FAILED",
        )
    ]
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("interrupt",) in client.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert ("fail", "job-1", 3, "GENERATION_FAILED") in registry.calls
    assert executor.state is WorkerState.DEGRADED


async def test_ws_disconnect_marks_only_the_worker_offline_and_cleans() -> None:
    class DisconnectClient(FakeClient):
        async def progress_events(
            self,
            prompt_id: str,
            *,
            stage_by_node: dict[str, ProgressStage] | None = None,
        ):
            self.calls.append(("ws", prompt_id, stage_by_node))
            self.progress_started.set()
            raise ComfyClientError(ComfyErrorCode.CONNECTION_CLOSED)
            yield  # pragma: no cover - async generator marker

    registry = FakeRegistry()
    client = DisconnectClient()
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("fail", "job-1", 3, "WORKER_UNAVAILABLE") in registry.calls
    assert ("interrupt",) in client.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.OFFLINE


async def test_ws_gpu_oom_quarantines_worker_with_stable_error() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.events = [
        ComfyProgressEvent(
            ProgressKind.ERROR,
            ProgressStage.INFERENCE,
            error_code="GPU_OOM",
        )
    ]
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("fail", "job-1", 3, "GPU_OOM") in registry.calls
    assert ("interrupt",) in client.calls
    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.DEGRADED


async def test_queue_failure_is_offline_and_never_echoes_sensitive_content() -> None:
    secret = "private prompt /model/path h3cb1.secret"
    registry = FakeRegistry()
    client = FakeClient()
    client.queue_error = ComfyClientError(ComfyErrorCode.UNAVAILABLE)
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(
        _job(),
        worker_id="comfy-worker-0",
        lease=_lease(prompt=secret),
    )

    assert ("fail", "job-1", 3, "WORKER_UNAVAILABLE") in registry.calls
    # The executor chooses a canonical id before POST /prompt, so it can
    # delete a graph even when ComfyUI accepted it but the response was lost.
    assert ("history", client.prompt_id) in client.calls
    assert secret not in repr(client.calls)
    assert ("free", True, True) in client.calls
    assert broker.calls[-1] == ("unregister",)
    assert secret not in repr(executor)
    assert executor.state is WorkerState.OFFLINE


async def test_callback_timeout_interrupts_and_fails_closed() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(
        registry,
        _compiler(),
        client,
        broker,
        callback_timeout_seconds=0.01,
    )

    await executor.execute(_job(), worker_id="comfy-worker-0", lease=_lease())

    assert ("interrupt",) in client.calls
    assert ("fail", "job-1", 3, "GENERATION_FAILED") in registry.calls
    assert ("history", client.prompt_id) in client.calls
    assert executor.state is WorkerState.DEGRADED


async def test_concurrent_execute_is_rejected_without_crossing_job_streams() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)
    first_lease = _lease(epoch=1)

    first = asyncio.create_task(
        executor.execute(_job("job-1"), worker_id="worker-0", lease=first_lease)
    )
    await client.progress_started.wait()
    await executor.execute(
        _job("job-2"),
        worker_id="worker-0",
        lease=_lease(epoch=2),
    )

    assert ("fail", "job-2", 2, "WORKER_UNAVAILABLE") in registry.calls
    assert sum(call[0] == "queue" for call in client.calls) == 1

    first_lease.cancel_event.set()
    await asyncio.wait_for(first, timeout=1)


async def test_health_requires_exactly_one_cuda_device() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    broker = FakeBroker()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    healthy = await executor.health()
    assert healthy.state is WorkerState.IDLE
    assert healthy.cuda_device_count == 1

    client.stats = ComfySystemStats(2, 2, 160_000, 120_000)
    degraded = await executor.health()
    assert degraded.state is WorkerState.DEGRADED

    client.stats_error = ComfyClientError(ComfyErrorCode.UNAVAILABLE)
    offline = await executor.health()
    assert offline.state is WorkerState.OFFLINE


async def test_startup_prewarm_is_readiness_only_after_offline_qualification() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, FakeBroker())

    health = await executor.prewarm()

    assert health.state is WorkerState.IDLE
    assert client.calls == [("stats",)]


async def test_prewarm_cannot_publish_idle_while_execution_is_busy() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    client.hold_progress = True
    executor = ComfyWorkerExecutor(registry, _compiler(), client, FakeBroker())
    lease = _lease()
    running = asyncio.create_task(
        executor.execute(_job(), worker_id="worker-0", lease=lease)
    )
    await client.progress_started.wait()

    health = await executor.prewarm()

    assert health.state is WorkerState.BUSY
    assert executor.state is WorkerState.BUSY
    lease.cancel_event.set()
    await asyncio.wait_for(running, timeout=1)


async def test_cleanup_failure_keeps_worker_degraded_after_success() -> None:
    registry = FakeRegistry()
    client = FakeClient()
    broker = FakeBroker()
    broker.raise_unregister = True
    broker.terminal_ready.set()
    executor = ComfyWorkerExecutor(registry, _compiler(), client, broker)

    await executor.execute(_job(), worker_id="worker-0", lease=_lease())

    assert ("history", client.prompt_id) in client.calls
    assert ("free", True, True) in client.calls
    assert executor.state is WorkerState.DEGRADED
