"""Single-concurrency ComfyUI executor for the fixed private H3 workflow.

This adapter deliberately has no logging surface.  In particular, the job's
prompt, compiled graph, and one-use callback capability are never formatted
into exceptions or retained after execution.  A ComfyUI WebSocket success is
only execution telemetry: the authenticated callback broker is the sole path
that can append and complete the deployment-selected result backend in
``JobRegistry``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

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
    InvalidWorkflowParameters,
    PrivateCallbackToken,
    T2VWorkflowCompiler,
    T2VWorkflowParameters,
    WorkflowCompilerError,
)
from app.comfy.i2v_workflow_compiler import (
    I2VWorkflowCompiler,
    I2VWorkflowParameters,
)
from app.core.job_registry import InvalidJobState, RunLease
from app.core.memory_store import wipe_bytearray
from app.core.scheduler import ScheduledJob, WorkerState
from app.worker.asset_server import PrivateAssetToken
from app.worker.callback_server import CallbackTerminalKind


class ExecutorErrorCode(StrEnum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    WORKER_UNAVAILABLE = "WORKER_UNAVAILABLE"
    GPU_OOM = "GPU_OOM"
    GENERATION_FAILED = "GENERATION_FAILED"
    ENCODING_FAILED = "ENCODING_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class _ExecutionFailure(RuntimeError):
    """Content-free terminal error received from reviewed Worker telemetry."""

    __slots__ = ("error_code",)

    def __init__(self, error_code: str) -> None:
        self.error_code = (
            "GPU_OOM" if error_code == "GPU_OOM" else "GENERATION_FAILED"
        )
        super().__init__(self.error_code)


@dataclass(frozen=True, slots=True)
class ExecutorHealth:
    state: WorkerState
    cuda_device_count: int
    free_vram_bytes: int


class ExecutorRegistry(Protocol):
    async def update_progress(
        self,
        job_id: str,
        *,
        run_epoch: int,
        stage: str,
        percent: int,
    ) -> object: ...

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> object: ...

    async def is_run_cancelled(self, job_id: str, *, run_epoch: int) -> bool: ...


class CallbackTerminal(Protocol):
    kind: object
    error_code: str | None


class CallbackBroker(Protocol):
    async def register(
        self,
        token: PrivateCallbackToken,
        *,
        job_id: str,
        run_epoch: int,
    ) -> object: ...

    async def wait_terminal(
        self,
        token: PrivateCallbackToken,
        *,
        timeout_seconds: float | None = None,
    ) -> CallbackTerminal: ...

    async def unregister(self, token: PrivateCallbackToken) -> None: ...

    async def commit(self, token: PrivateCallbackToken) -> None: ...


class AssetBroker(Protocol):
    async def register(
        self,
        token: PrivateAssetToken,
        buffer: bytearray,
        *,
        job_id: str,
        run_epoch: int,
        worker_id: str,
        asset_role: str,
    ) -> None: ...

    async def unregister(self, token: PrivateAssetToken) -> None: ...


class ComfyClient(Protocol):
    async def queue_prompt(
        self,
        workflow: Mapping[str, Any],
        *,
        prompt_id: str | None = None,
    ) -> object: ...

    async def interrupt(self) -> None: ...

    async def delete_history(self, prompt_id: str) -> None: ...

    async def clear_history(self) -> None: ...

    async def clear_pending_queue(self) -> None: ...

    async def queue_counts(self) -> object: ...

    async def history_state(self, prompt_id: str) -> ComfyHistoryState: ...

    async def free_memory(
        self,
        *,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> None: ...

    async def system_stats(self) -> ComfySystemStats: ...

    def progress_events(
        self,
        prompt_id: str,
        *,
        stage_by_node: Mapping[str, ProgressStage] | None = None,
    ) -> Any: ...


# ComfyUI emits node-local percentages whose denominators are unrelated.  The
# Registry contract, however, is a single monotonic public percentage.  Keep
# both VAE decoders in one sanitised stage and map events monotonically below.
_STAGE_BY_NODE = {
    "10": ProgressStage.VAE_DECODE,
    "23": ProgressStage.VAE_DECODE,
}
_TERMINAL_ERROR_CODES = frozenset(
    {
        "GPU_OOM",
        "GENERATION_FAILED",
        "ENCODING_FAILED",
        "RESULT_TOO_LARGE",
        "RESULT_STORAGE_FAILED",
    }
)


class ComfyWorkerExecutor:
    """Run one assigned lease against one loopback-only ComfyUI worker."""

    def __init__(
        self,
        registry: ExecutorRegistry,
        compiler: T2VWorkflowCompiler,
        client: ComfyUIClient,
        broker: CallbackBroker,
        *,
        i2v_compiler: I2VWorkflowCompiler | None = None,
        asset_broker: AssetBroker | None = None,
        callback_timeout_seconds: float = 900.0,
        history_settle_timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(compiler, T2VWorkflowCompiler):
            raise TypeError("compiler must be T2VWorkflowCompiler")
        if (
            isinstance(callback_timeout_seconds, bool)
            or callback_timeout_seconds <= 0
        ):
            raise ValueError("callback_timeout_seconds must be positive")
        if (
            isinstance(history_settle_timeout_seconds, bool)
            or history_settle_timeout_seconds <= 0
        ):
            raise ValueError("history_settle_timeout_seconds must be positive")
        self._registry = registry
        self._compiler = compiler
        self._i2v_compiler = i2v_compiler
        self._client = client
        self._broker = broker
        self._asset_broker = asset_broker
        self._callback_timeout_seconds = callback_timeout_seconds
        self._history_settle_timeout_seconds = history_settle_timeout_seconds
        self._state = WorkerState.STARTING
        self._state_lock = asyncio.Lock()
        self._execution_lock = asyncio.Lock()

    @property
    def state(self) -> WorkerState:
        return self._state

    async def mark_unavailable(self) -> None:
        """Quarantine this executor after an unexpected actor-level failure."""

        await self._set_state(WorkerState.OFFLINE)

    async def health(self) -> ExecutorHealth:
        """Require exactly one CUDA device before declaring the worker IDLE."""

        try:
            stats = await self._client.system_stats()
            if stats.cuda_device_count != 1 or stats.free_vram_bytes <= 0:
                await self._set_state(WorkerState.DEGRADED)
            else:
                async with self._state_lock:
                    if self._state is not WorkerState.BUSY:
                        self._state = WorkerState.IDLE
        except Exception:
            await self._set_state(WorkerState.OFFLINE)
            return ExecutorHealth(WorkerState.OFFLINE, 0, 0)
        return ExecutorHealth(
            self._state,
            stats.cuda_device_count,
            stats.free_vram_bytes,
        )

    async def prewarm(self) -> ExecutorHealth:
        """Run the fail-closed startup readiness phase.

        Media/model warm-up is a deployment qualification run through the
        repository-pinned callback workflow in ``scripts/m2_real_validation.py``.
        Startup deliberately does not generate synthetic media or accept an
        arbitrary caller-provided graph.  This phase verifies the live device;
        the runtime verifier has already checked every model and source digest.
        """

        async with self._state_lock:
            if self._state is not WorkerState.BUSY:
                self._state = WorkerState.STARTING
        return await self.health()

    async def execute(
        self,
        job: ScheduledJob,
        *,
        worker_id: str,
        lease: RunLease,
    ) -> None:
        if self._execution_lock.locked():
            await self._fail(job.job_id, lease.run_epoch, "WORKER_UNAVAILABLE")
            return

        async with self._execution_lock:
            await self._set_state(WorkerState.BUSY)
            token: PrivateCallbackToken | None = None
            asset_token: PrivateAssetToken | None = None
            prompt_id: str | None = None
            callback_registered = False
            asset_registered = False
            failed = False
            cancelled = False
            cleanup_failed = False
            failure_state = WorkerState.DEGRADED
            last_public_percent = 0
            pending_commit = False
            queue_attempted = False
            parameters: T2VWorkflowParameters | I2VWorkflowParameters | None = None
            compiled: object | None = None
            workflow: Mapping[str, Any] | None = None
            run_epoch = lease.run_epoch
            cancel_event = lease.cancel_event
            try:
                if await self._is_cancelled(job.job_id, run_epoch, cancel_event):
                    cancelled = True
                    return
                if lease.mode not in {"t2v", "i2v"}:
                    failed = True
                    await self._fail(
                        job.job_id, run_epoch, "INVALID_ARGUMENT"
                    )
                    return

                parameters = self._parameters_from_lease(lease)
                token = PrivateCallbackToken.issue()
                await self._broker.register(
                    token,
                    job_id=job.job_id,
                    run_epoch=run_epoch,
                )
                callback_registered = True
                if lease.mode == "i2v":
                    if self._i2v_compiler is None or self._asset_broker is None:
                        raise InvalidWorkflowParameters()
                    asset_buffer: bytearray | None = None
                    try:
                        asset_buffer = lease.take_asset("input_image")
                        asset_token = PrivateAssetToken.issue()
                        await self._asset_broker.register(
                            asset_token,
                            asset_buffer,
                            job_id=job.job_id,
                            run_epoch=run_epoch,
                            worker_id=worker_id,
                            asset_role="input_image",
                        )
                        asset_registered = True
                        asset_buffer = None
                    finally:
                        wipe_bytearray(asset_buffer)
                    compiled = self._i2v_compiler.compile(
                        parameters,
                        callback_token=token,
                        asset_token=asset_token,
                    )
                else:
                    compiled = self._compiler.compile(
                        parameters,
                        callback_token=token,
                    )
                workflow = compiled.to_prompt()
                # Supply our own opaque id so cleanup remains possible when
                # ComfyUI accepts the graph but the HTTP response is lost.
                prompt_id = str(uuid4())
                queue_attempted = True
                try:
                    submission = await self._client.queue_prompt(
                        workflow,
                        prompt_id=prompt_id,
                    )
                    if self._submission_prompt_id(submission) != prompt_id:
                        raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
                finally:
                    # ComfyUI now owns the graph (or may own it when the
                    # response was lost).  Drop every Gateway-side Prompt and
                    # parameter reference before waiting for inference.
                    lease.clear_sensitive()
                    parameters = None
                    compiled = None
                    workflow = None

                callback_task = asyncio.create_task(
                    self._broker.wait_terminal(
                        token,
                        timeout_seconds=self._callback_timeout_seconds,
                    ),
                    name="h3-comfy-callback-waiter",
                )
                websocket_task = asyncio.create_task(
                    self._consume_progress(
                        job.job_id,
                        run_epoch,
                        prompt_id,
                        initial_percent=last_public_percent,
                    ),
                    name="h3-comfy-progress-waiter",
                )
                cancel_task = asyncio.create_task(
                    cancel_event.wait(),
                    name="h3-comfy-cancel-waiter",
                )
                try:
                    terminal = await self._wait_for_terminal(
                        callback_task,
                        websocket_task,
                        cancel_task,
                    )
                    if terminal is None:
                        cancelled = True
                        await self._safe_interrupt()
                        return
                    kind = getattr(terminal, "kind", None)
                    if kind == CallbackTerminalKind.COMPLETE or kind == "complete":
                        # Callback completion proves all bytes arrived; the WS
                        # boundary proves ComfyUI returned from the output node
                        # and wrote history.  Only their conjunction may seal
                        # the Registry result as READY.
                        pending_commit = True
                        return
                    failed = True
                    await self._safe_interrupt()
                    await self._fail(
                        job.job_id,
                        run_epoch,
                        self._terminal_error_code(terminal),
                    )
                finally:
                    for task in (callback_task, websocket_task, cancel_task):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(
                        callback_task,
                        websocket_task,
                        cancel_task,
                        return_exceptions=True,
                    )
            except asyncio.CancelledError:
                cancel_event.set()
                cancelled = True
                await self._safe_interrupt()
                raise
            except (InvalidWorkflowParameters, WorkflowCompilerError):
                failed = True
                await self._fail(job.job_id, run_epoch, "INVALID_ARGUMENT")
            except _ExecutionFailure as exc:
                failed = True
                await self._safe_interrupt()
                await self._fail(job.job_id, run_epoch, exc.error_code)
            except ComfyClientError:
                failed = True
                failure_state = WorkerState.OFFLINE
                await self._safe_interrupt()
                await self._fail(
                    job.job_id, run_epoch, "WORKER_UNAVAILABLE"
                )
            except TimeoutError:
                failed = True
                await self._safe_interrupt()
                await self._fail(
                    job.job_id, run_epoch, "GENERATION_FAILED"
                )
            except Exception:
                failed = True
                await self._safe_interrupt()
                await self._fail(
                    job.job_id, run_epoch, "GENERATION_FAILED"
                )
            finally:
                # Also cover validation/compiler failures before /prompt.
                lease.clear_sensitive()
                parameters = None
                compiled = None
                workflow = None
                if asset_registered and asset_token is not None:
                    try:
                        assert self._asset_broker is not None
                        await self._asset_broker.unregister(asset_token)
                    except Exception:
                        cleanup_failed = True
                asset_registered = False
                asset_token = None
                try:
                    if prompt_id is not None and queue_attempted:
                        history_state = await self._settle_and_clear_history(prompt_id)
                        if (
                            pending_commit
                            and history_state is not ComfyHistoryState.SUCCESS
                        ):
                            pending_commit = False
                            failed = True
                    else:
                        await self._client.clear_history()
                except Exception:
                    pending_commit = False
                    failed = True
                    try:
                        await self._force_quiesce_and_clear_history()
                    except Exception:
                        cleanup_failed = True
                # ComfyUI retains node outputs, latents, decoded tensors and
                # prompt references in its execution cache even after history
                # deletion.  Clear that cache on every terminal path.  Pinned
                # ComfyUI v0.32 treats free_memory=true as unload-by-default
                # when the explicit unload flag is false, so success currently
                # unloads weights too; this privacy-first behavior must be
                # included in the M2 latency benchmark rather than described
                # as a model-retaining prewarm.
                try:
                    await self._client.free_memory(
                        unload_models=failed or cancelled or cleanup_failed,
                        free_memory=True,
                    )
                except Exception:
                    cleanup_failed = True
                if pending_commit and not cleanup_failed and token is not None:
                    try:
                        await self._broker.commit(token)
                    except Exception:
                        cleanup_failed = True
                # Revoke only after the optional two-phase commit.  An
                # uncommitted COMPLETE is deliberately failed and its partial
                # accumulator wiped by broker.unregister().
                if callback_registered and token is not None:
                    try:
                        await self._broker.unregister(token)
                    except Exception:
                        cleanup_failed = True
                        try:
                            await self._client.free_memory(
                                unload_models=True,
                                free_memory=True,
                            )
                        except Exception:
                            pass
                # Drop all sensitive references before publishing a reusable
                # state.  Python does not promise physical DRAM erasure.
                token = None
                prompt_id = None
                if cleanup_failed:
                    await self._set_state(WorkerState.DEGRADED)
                elif failed:
                    await self._set_state(failure_state)
                elif cancelled:
                    await self._set_state(WorkerState.IDLE)
                else:
                    await self._set_state(WorkerState.IDLE)

    async def _wait_for_terminal(
        self,
        callback_task: asyncio.Task[CallbackTerminal],
        websocket_task: asyncio.Task[None],
        cancel_task: asyncio.Task[bool],
    ) -> CallbackTerminal | None:
        progress_task: asyncio.Task[None] | None = websocket_task
        callback_result: CallbackTerminal | None = None
        while True:
            waiters: set[asyncio.Task[Any]] = {cancel_task}
            if callback_result is None:
                waiters.add(callback_task)
            if progress_task is not None:
                waiters.add(progress_task)
            done, _pending = await asyncio.wait(
                waiters,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if callback_task in done:
                callback_result = callback_task.result()
                if getattr(callback_result, "kind", None) in {
                    CallbackTerminalKind.ABORTED,
                    CallbackTerminalKind.FAILED,
                    "aborted",
                    "failed",
                }:
                    return callback_result
            if progress_task is not None and progress_task in done:
                error = progress_task.exception()
                if error is not None:
                    kind = getattr(callback_result, "kind", None)
                    if kind in {CallbackTerminalKind.COMPLETE, "complete"}:
                        # A lost WS can race with the HTTP output callback.
                        # Query the content-discarding history status before
                        # deciding whether the graph actually completed.
                        return callback_result
                    if kind not in {
                        CallbackTerminalKind.ABORTED,
                        CallbackTerminalKind.FAILED,
                        "aborted",
                        "failed",
                    }:
                        raise error
                progress_task = None
            if callback_result is not None and progress_task is None:
                return callback_result
            if cancel_task in done:
                # Registry failures set the same lease event immediately
                # before the broker publishes its terminal.  Give that
                # authoritative notification one scheduler turn to win the
                # race; a genuine user DELETE has no callback to observe.
                await asyncio.sleep(0)
                if callback_task.done():
                    callback_result = callback_task.result()
                    kind = getattr(callback_result, "kind", None)
                    if kind in {CallbackTerminalKind.COMPLETE, "complete"}:
                        # READY is not committed yet, so a real user DELETE
                        # still wins over a stalled post-output Comfy graph.
                        return None
                    return callback_result
                return None

    async def _settle_and_clear_history(
        self,
        prompt_id: str,
    ) -> ComfyHistoryState:
        """Wait for Comfy task_done, then remove specific and orphan history."""

        async with asyncio.timeout(self._history_settle_timeout_seconds):
            while True:
                state = await self._client.history_state(prompt_id)
                if state is not ComfyHistoryState.ABSENT:
                    break
                await asyncio.sleep(0.01)
        await self._client.delete_history(prompt_id)
        await self._client.clear_history()
        return state

    async def _force_quiesce_and_clear_history(self) -> None:
        """Fail-closed orphan cleanup for a lost response or WS/history race."""

        await self._safe_interrupt()
        await self._client.clear_pending_queue()
        async with asyncio.timeout(self._history_settle_timeout_seconds):
            while True:
                counts = await self._client.queue_counts()
                running = getattr(counts, "running", None)
                pending = getattr(counts, "pending", None)
                if running == 0 and pending == 0:
                    break
                if not isinstance(running, int) or not isinstance(pending, int):
                    raise RuntimeError("invalid sanitised queue counts")
                await asyncio.sleep(0.01)
        await self._client.clear_history()

    async def _consume_progress(
        self,
        job_id: str,
        run_epoch: int,
        prompt_id: str,
        *,
        initial_percent: int = 0,
    ) -> None:
        events = self._client.progress_events(
            prompt_id,
            stage_by_node=_STAGE_BY_NODE,
        )
        public_percent = initial_percent
        async for event in events:  # type: ignore[union-attr]
            if not isinstance(event, ComfyProgressEvent):
                raise RuntimeError("invalid progress event")
            if event.kind is ProgressKind.PROGRESS and event.percent is not None:
                stage = event.stage.value
                if stage not in {"inference", "vae_decode"}:
                    continue
                # Sampling and the two VAE nodes each restart ComfyUI's raw
                # counter.  Expose a stable monotonic range instead of leaking
                # those unrelated counters into Registry validation.
                if stage == "inference":
                    candidate = min(69, max(1, event.percent * 69 // 100))
                else:
                    candidate = min(79, max(70, 70 + event.percent * 9 // 100))
                percent = max(public_percent, candidate)
                if percent == public_percent:
                    continue
                try:
                    await self._registry.update_progress(
                        job_id,
                        run_epoch=run_epoch,
                        stage=stage,
                        percent=percent,
                    )
                except InvalidJobState:
                    # The authenticated output callback can advance the same
                    # run to ENCODING before a final VAE WS message arrives.
                    # That telemetry is stale, not a generation failure.
                    return
                public_percent = percent
            elif event.kind in {ProgressKind.ERROR, ProgressKind.INTERRUPTED}:
                raise _ExecutionFailure(event.error_code or "GENERATION_FAILED")

    @staticmethod
    def _parameters_from_lease(
        lease: RunLease,
    ) -> T2VWorkflowParameters | I2VWorkflowParameters:
        params = lease.params
        try:
            parameter_type = (
                I2VWorkflowParameters if lease.mode == "i2v" else T2VWorkflowParameters
            )
            return parameter_type(
                prompt=lease.prompt,
                width=params["width"],
                height=params["height"],
                duration_seconds=params["duration_seconds"],
                seed=params["seed"],
                steps=params["steps"],
                audio=params["audio"],
            )
        except (KeyError, TypeError, ValueError):
            raise InvalidWorkflowParameters() from None

    @staticmethod
    def _submission_prompt_id(submission: object) -> str:
        prompt_id = getattr(submission, "prompt_id", None)
        if not isinstance(prompt_id, str) or not prompt_id:
            raise ComfyClientError(ComfyErrorCode.INVALID_RESPONSE)
        return prompt_id

    async def _is_cancelled(
        self,
        job_id: str,
        run_epoch: int,
        cancel_event: asyncio.Event,
    ) -> bool:
        if cancel_event.is_set():
            return True
        try:
            return await self._registry.is_run_cancelled(
                job_id,
                run_epoch=run_epoch,
            )
        except Exception:
            cancel_event.set()
            return True

    async def _safe_interrupt(self) -> None:
        try:
            await self._client.interrupt()
        except Exception:
            return

    async def _fail(self, job_id: str, run_epoch: int, error_code: str) -> None:
        safe_code = (
            error_code
            if error_code
            in _TERMINAL_ERROR_CODES | {"WORKER_UNAVAILABLE", "INVALID_ARGUMENT"}
            else "GENERATION_FAILED"
        )
        try:
            await self._registry.fail_job(
                job_id,
                run_epoch=run_epoch,
                error_code=safe_code,
            )
        except Exception:
            # Concurrent DELETE owns stale-run races; never resurrect content.
            return

    @staticmethod
    def _terminal_error_code(terminal: CallbackTerminal) -> str:
        code = getattr(terminal, "error_code", None)
        if isinstance(code, str) and code in _TERMINAL_ERROR_CODES:
            return code
        return "GENERATION_FAILED"

    async def _set_state(self, state: WorkerState) -> None:
        async with self._state_lock:
            self._state = state


__all__ = [
    "CallbackBroker",
    "ComfyWorkerExecutor",
    "ExecutorErrorCode",
    "ExecutorHealth",
    "ExecutorRegistry",
]
