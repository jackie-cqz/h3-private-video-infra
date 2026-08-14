"""FastAPI application factory for the private Gateway."""

from __future__ import annotations

import asyncio
import signal
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.api import assets, events, health, jobs, results
from app.comfy.client import ComfyClientConfig, ComfyUIClient
from app.comfy.workflow_compiler import (
    REQUIRED_NODE_TYPES,
    T2VModelVariant,
    T2VWorkflowCompiler,
)
from app.comfy.i2v_workflow_compiler import (
    I2V_REQUIRED_NODE_TYPES,
    I2VWorkflowCompiler,
)
from app.core.auth import (
    BearerTokenAuthenticator,
    CredentialLoader,
    CredentialStore,
)
from app.core.config import (
    ResultStorageMode,
    RuntimeSettings,
    WorkerBackend,
    load_runtime_settings,
)
from app.core.errors import install_error_handlers
from app.core.job_registry import JobRegistry
from app.core.limits import TokenBucketLimiter
from app.core.memory_pressure import (
    MemoryPressureController,
    MemoryPressureThresholds,
    MemorySample,
    read_effective_memory_sample,
)
from app.core.redaction import configure_safe_logging
from app.core.result_store import MemoryResultStore, ResultStorageError, ResultStore
from app.core.scheduler import Scheduler, WorkerState
from app.core.persistent_result_store import PersistentResultStore
from app.mock.worker import MockWorker, MockWorkerConfig
from app.security.startup_checks import StartupCheckRunner, build_m1_startup_checks
from app.worker.callback_server import LoopbackCallbackBroker
from app.worker.asset_server import LoopbackAssetBroker
from app.worker.comfy_executor import ComfyWorkerExecutor
from app.worker.comfy_pool import ComfyExecutorPool


COMFY_REQUIRED_NODE_TYPES = REQUIRED_NODE_TYPES | I2V_REQUIRED_NODE_TYPES


async def _lifecycle_sweeper(registry: JobRegistry, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except TimeoutError:
            try:
                await registry.sweep()
            except ResultStorageError:
                # Retain the job and retry cleanup on the next sweep. Never
                # expose a path-bearing OSError through the task exception.
                continue


async def _memory_pressure_monitor(
    controller: MemoryPressureController,
    stop: asyncio.Event,
    *,
    poll_interval_seconds: float,
) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval_seconds)
        except TimeoutError:
            await controller.run_once()


async def _quiesce_comfy_worker(
    client: ComfyUIClient,
    *,
    timeout_seconds: float = 30.0,
) -> None:
    """Fail closed until the dedicated Worker has no orphaned execution."""

    await client.clear_pending_queue()
    await client.interrupt()
    async with asyncio.timeout(timeout_seconds):
        while True:
            counts = await client.queue_counts()
            if counts.running == 0 and counts.pending == 0:
                break
            await asyncio.sleep(0.05)
    await client.clear_history()
    await client.free_memory(unload_models=True, free_memory=True)


async def _comfy_recovery_monitor(
    client: ComfyUIClient,
    worker: ComfyWorkerExecutor,
    scheduler: Scheduler,
    stop: asyncio.Event,
    worker_id: str,
    *,
    poll_interval_seconds: float = 2.0,
) -> None:
    """Recover a degraded dedicated Worker only through a clean health pass."""

    if poll_interval_seconds <= 0:
        raise ValueError("recovery poll interval must be positive")

    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval_seconds)
            continue
        except TimeoutError:
            pass
        if worker.state in {WorkerState.IDLE, WorkerState.BUSY}:
            continue
        try:
            await _quiesce_comfy_worker(client)
            await client.require_node_types(COMFY_REQUIRED_NODE_TYPES)
            await worker.health()
        except Exception:
            pass
        await scheduler.sync_executor_state(worker_id)


def create_app(
    *,
    settings: RuntimeSettings | None = None,
    credential_store: CredentialStore | None = None,
    mock_worker_config: MockWorkerConfig | None = None,
    registry_clock: callable | None = None,
    comfy_client: ComfyUIClient | None = None,
    comfy_clients: tuple[ComfyUIClient, ...] | None = None,
    callback_broker: LoopbackCallbackBroker | None = None,
    asset_broker: LoopbackAssetBroker | None = None,
    result_store: ResultStore | None = None,
    memory_sampler: callable | None = None,
) -> FastAPI:
    """Build one isolated process-local service; tests may inject safe state."""

    runtime = settings or load_runtime_settings()
    loader = CredentialLoader(runtime.credentials_file) if runtime.credentials_file else None
    if credential_store is None:
        if loader is None:
            raise RuntimeError("credentials are not configured")
        else:
            credential_store = CredentialStore.from_loader(loader)

    audit = configure_safe_logging(runtime.service_name)
    if result_store is None:
        if runtime.result_storage_mode is ResultStorageMode.PERSISTENT:
            assert runtime.result_storage_directory is not None
            result_store = PersistentResultStore(
                runtime.result_storage_directory,
                quota_bytes=runtime.result_storage_quota_bytes,
                min_free_bytes=runtime.result_storage_min_free_bytes,
            )
        else:
            result_store = MemoryResultStore()
    try:
        configured_store_mode = result_store.mode
    except Exception:
        raise ValueError("result store mode is invalid") from None
    if not isinstance(configured_store_mode, ResultStorageMode):
        raise ValueError("result store mode is invalid")
    if configured_store_mode is not runtime.result_storage_mode:
        raise ValueError("result store mode does not match runtime configuration")
    registry_kwargs = {
        "result_ttl_seconds": runtime.result_ttl_seconds,
        "tombstone_ttl_seconds": runtime.tombstone_ttl_seconds,
        "max_result_bytes": runtime.max_result_bytes,
        "max_result_readers": runtime.max_result_readers,
        "event_buffer_bytes": runtime.max_event_buffer_bytes,
        "result_store": result_store,
    }
    if registry_clock is not None:
        registry_kwargs["clock"] = registry_clock
    registry = JobRegistry(**registry_kwargs)
    use_comfy = runtime.worker_backend is WorkerBackend.COMFY
    compiler: T2VWorkflowCompiler | None = None
    i2v_compiler: I2VWorkflowCompiler | None = None
    configured_clients: tuple[ComfyUIClient, ...] = ()
    comfy_executors: tuple[ComfyWorkerExecutor, ...] = ()
    if use_comfy:
        if mock_worker_config is not None:
            raise ValueError("mock worker configuration is incompatible with ComfyUI")
        if comfy_client is not None and comfy_clients is not None:
            raise ValueError("configure either one Comfy client or a client topology")
        if comfy_clients is not None:
            if len(comfy_clients) != runtime.comfy_worker_count:
                raise ValueError("Comfy client topology does not match configuration")
            configured_clients = tuple(comfy_clients)
        elif comfy_client is not None:
            if runtime.comfy_worker_count != 1:
                raise ValueError("one injected Comfy client requires one worker")
            configured_clients = (comfy_client,)
        else:
            configured_clients = tuple(
                ComfyUIClient(
                    ComfyClientConfig(
                        host="127.0.0.1",
                        port=runtime.comfy_port + index,
                    )
                )
                for index in range(runtime.comfy_worker_count)
            )
        comfy_client = configured_clients[0]
        callback_broker = callback_broker or LoopbackCallbackBroker(registry)
        asset_broker = asset_broker or LoopbackAssetBroker()
        compiler = T2VWorkflowCompiler(
            available_node_types=COMFY_REQUIRED_NODE_TYPES,
            model_variant=T2VModelVariant(runtime.comfy_model_variant.value),
        )
        i2v_compiler = I2VWorkflowCompiler(
            available_node_types=COMFY_REQUIRED_NODE_TYPES,
            model_variant=T2VModelVariant(runtime.comfy_model_variant.value),
        )
        comfy_executors = tuple(
            ComfyWorkerExecutor(
                registry,
                compiler,
                client,
                callback_broker,
                i2v_compiler=i2v_compiler,
                asset_broker=asset_broker,
            )
            for client in configured_clients
        )
        worker = ComfyExecutorPool(
            {
                f"comfy-worker-{index}": executor
                for index, executor in enumerate(comfy_executors)
            }
        )
        worker_count = runtime.comfy_worker_count
        worker_id_prefix = "comfy-worker"
    else:
        if (
            comfy_client is not None
            or comfy_clients is not None
            or callback_broker is not None
            or asset_broker is not None
        ):
            raise ValueError("ComfyUI components require the ComfyUI backend")
        worker = MockWorker(registry, config=mock_worker_config)
        worker_count = 4
        worker_id_prefix = "mock-worker"
    scheduler = Scheduler(
        registry,
        worker,
        worker_count=worker_count,
        max_queue_size=runtime.max_queue_size,
        max_owner_submitted_jobs=runtime.max_owner_submitted_jobs,
        max_token_running_jobs=runtime.max_token_running_jobs,
        worker_id_prefix=worker_id_prefix,
    )
    pressure_thresholds = MemoryPressureThresholds(
        minimum_effective_bytes=runtime.memory_minimum_effective_bytes,
        pressure_available_bytes=runtime.memory_pressure_available_bytes,
        critical_available_bytes=runtime.memory_critical_available_bytes,
        emergency_available_bytes=runtime.memory_emergency_available_bytes,
        recovery_hysteresis_bytes=runtime.memory_recovery_hysteresis_bytes,
        recovery_samples=runtime.memory_recovery_samples,
        pressure_result_ttl_seconds=runtime.memory_pressure_result_ttl_seconds,
        pressure_large_asset_bytes=runtime.memory_pressure_large_asset_bytes,
    )
    pressure_controller = MemoryPressureController(
        registry,
        scheduler,
        pressure_thresholds,
        sampler=memory_sampler or read_effective_memory_sample,
    )
    pressure_monitor_enabled = runtime.is_production or memory_sampler is not None
    stop_sweeper = asyncio.Event()

    def reload_credentials() -> bool:
        if loader is None:
            return False
        try:
            credential_store.reload()
        except Exception:
            # Reload is fail-safe: keep the last valid snapshot and retain only
            # a stable, content-free audit code.
            audit.emit(
                "credential-reload-failed",
                error_code="CREDENTIAL_RELOAD_FAILED",
            )
            return False
        audit.emit("credentials-reloaded")
        return True

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        signal_handler_installed = False
        sweeper: asyncio.Task[None] | None = None
        pressure_monitor: asyncio.Task[None] | None = None
        recovery_monitors: list[asyncio.Task[None]] = []
        try:
            StartupCheckRunner(
                build_m1_startup_checks(runtime, credential_store, loader=loader)
            ).run()
            await result_store.startup()
            if pressure_monitor_enabled:
                await pressure_controller.initialize(
                    enforce_minimum=runtime.is_production
                )
            if use_comfy:
                assert configured_clients
                assert callback_broker is not None
                assert asset_broker is not None
                assert compiler is not None
                assert i2v_compiler is not None
                for client, executor in zip(
                    configured_clients,
                    comfy_executors,
                    strict=True,
                ):
                    await _quiesce_comfy_worker(client)
                    available_node_types = await client.require_node_types(
                        COMFY_REQUIRED_NODE_TYPES
                    )
                    compiler.assert_worker_compatible(available_node_types)
                    i2v_compiler.assert_worker_compatible(available_node_types)
                    executor_health = await executor.prewarm()
                    if (
                        executor_health.state is not WorkerState.IDLE
                        or executor_health.cuda_device_count != 1
                        or executor_health.free_vram_bytes <= 0
                    ):
                        raise RuntimeError("ComfyUI worker readiness check failed")
                await callback_broker.start()
                await asset_broker.start()

            await scheduler.start()
            if loader is not None:
                try:
                    asyncio.get_running_loop().add_signal_handler(
                        signal.SIGHUP,
                        reload_credentials,
                    )
                    signal_handler_installed = True
                except (NotImplementedError, RuntimeError):
                    signal_handler_installed = False
            sweeper = asyncio.create_task(
                _lifecycle_sweeper(registry, stop_sweeper),
                name="h3-lifecycle-sweeper",
            )
            if pressure_monitor_enabled:
                pressure_monitor = asyncio.create_task(
                    _memory_pressure_monitor(
                        pressure_controller,
                        stop_sweeper,
                        poll_interval_seconds=(
                            runtime.memory_poll_interval_seconds
                        ),
                    ),
                    name="h3-memory-pressure-monitor",
                )
            if use_comfy:
                for index, (client, executor) in enumerate(
                    zip(configured_clients, comfy_executors, strict=True)
                ):
                    recovery_monitors.append(
                        asyncio.create_task(
                            _comfy_recovery_monitor(
                                client,
                                executor,
                                scheduler,
                                stop_sweeper,
                                f"comfy-worker-{index}",
                            ),
                            name=f"h3-comfy-recovery-monitor-{index}",
                        )
                    )
            yield
        finally:
            app.state.draining = True
            if signal_handler_installed:
                with suppress(Exception):
                    asyncio.get_running_loop().remove_signal_handler(signal.SIGHUP)
            stop_sweeper.set()
            if sweeper is not None:
                with suppress(Exception):
                    await sweeper
            if pressure_monitor is not None:
                with suppress(Exception):
                    await pressure_monitor
            for recovery_monitor in recovery_monitors:
                with suppress(Exception):
                    await recovery_monitor
            # Allow one full executor history-settle/cleanup budget before
            # cancellation; then run an independent dedicated-Worker scrub.
            with suppress(Exception):
                await scheduler.shutdown(drain=False, timeout=12.0)
            if use_comfy:
                assert callback_broker is not None
                assert asset_broker is not None
                for client in configured_clients:
                    with suppress(Exception):
                        await _quiesce_comfy_worker(client, timeout_seconds=10.0)
                with suppress(Exception):
                    await callback_broker.stop()
                with suppress(Exception):
                    await asset_broker.stop()
                for client in configured_clients:
                    with suppress(Exception):
                        await client.aclose()
            cleanup_failed = False
            try:
                await registry.shutdown()
            except Exception:
                cleanup_failed = True
            try:
                await result_store.close()
            except Exception:
                cleanup_failed = True
            if cleanup_failed:
                raise RuntimeError("final result cleanup failed")

    app = FastAPI(
        title="H3 Private Gateway",
        version=runtime.version,
        debug=False,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = runtime
    app.state.credential_store = credential_store
    app.state.authenticator = BearerTokenAuthenticator(credential_store)
    app.state.rate_limiter = TokenBucketLimiter(
        capacity=runtime.request_rate_capacity,
        refill_per_second=runtime.request_rate_refill_per_second,
        max_keys=runtime.rate_limit_max_keys,
    )
    app.state.audit = audit
    app.state.registry = registry
    app.state.result_store = result_store
    app.state.scheduler = scheduler
    app.state.memory_pressure = pressure_controller
    app.state.worker = worker
    app.state.comfy_executors = comfy_executors
    app.state.workflow_compiler = compiler
    app.state.i2v_workflow_compiler = i2v_compiler
    app.state.comfy_client = comfy_client
    app.state.comfy_clients = configured_clients
    app.state.callback_broker = callback_broker
    app.state.asset_broker = asset_broker
    app.state.supported_modes = ("t2v", "i2v")
    app.state.draining = False
    app.state.reload_credentials = reload_credentials
    install_error_handlers(app, reporter=audit.report_error)

    @app.middleware("http")
    async def no_store_responses(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(health.router)
    app.include_router(jobs.router)
    app.include_router(assets.router)
    app.include_router(events.router)
    app.include_router(results.router)
    return app


__all__ = ["create_app"]
