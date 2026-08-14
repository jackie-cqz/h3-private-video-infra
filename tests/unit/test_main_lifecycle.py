"""M2 Gateway lifecycle wiring for the fixed single ComfyUI worker."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.comfy.client import (
    ComfyClientError,
    ComfyErrorCode,
    ComfyQueueCounts,
    ComfySystemStats,
)
from app.comfy.workflow_compiler import REQUIRED_NODE_TYPES, T2VModelVariant
from app.core.auth import CredentialStore, TokenRecord
from app.core.config import (
    ComfyModelVariant,
    Environment,
    ResultStorageMode,
    RuntimeSettings,
    SettingsError,
    WorkerBackend,
    load_runtime_settings,
)
from app.core.persistent_result_store import PersistentResultStore
from app.core.result_store import MemoryResultStore
from app.core.scheduler import WorkerState
from app.main import COMFY_REQUIRED_NODE_TYPES, _comfy_recovery_monitor, create_app
from app.mock.worker import MockWorker
from app.worker.comfy_executor import ComfyWorkerExecutor
from app.worker.comfy_pool import ComfyExecutorPool


def _store() -> CredentialStore:
    secret = base64.urlsafe_b64encode(b"m" * 32).decode("ascii").rstrip("=")
    return CredentialStore(
        [TokenRecord.from_secret(kid="main", owner_id="owner", secret=secret)]
    )


@dataclass
class _FakeComfyClient:
    events: list[str]
    stats: ComfySystemStats = field(
        default_factory=lambda: ComfySystemStats(
            device_count=1,
            cuda_device_count=1,
            total_vram_bytes=40_000,
            free_vram_bytes=30_000,
        )
    )
    node_error: Exception | None = None

    async def require_node_types(self, required: object) -> frozenset[str]:
        self.events.append("require-node-types")
        assert frozenset(required) == COMFY_REQUIRED_NODE_TYPES  # type: ignore[arg-type]
        if self.node_error is not None:
            raise self.node_error
        return COMFY_REQUIRED_NODE_TYPES

    async def clear_pending_queue(self) -> None:
        self.events.append("queue-clear")

    async def interrupt(self) -> None:
        self.events.append("interrupt")

    async def queue_counts(self) -> ComfyQueueCounts:
        self.events.append("queue-counts")
        return ComfyQueueCounts(running=0, pending=0)

    async def clear_history(self) -> None:
        self.events.append("history-clear")

    async def free_memory(
        self,
        *,
        unload_models: bool = True,
        free_memory: bool = True,
    ) -> None:
        assert unload_models and free_memory
        self.events.append("free")

    async def system_stats(self) -> ComfySystemStats:
        self.events.append("system-stats")
        return self.stats

    async def aclose(self) -> None:
        self.events.append("client-close")


@dataclass
class _FakeBroker:
    events: list[str]
    started: bool = False

    async def start(self) -> None:
        self.events.append("broker-start")
        self.started = True

    async def stop(self) -> None:
        self.events.append("broker-stop")
        self.started = False


def _comfy_settings(
    *,
    variant: ComfyModelVariant = ComfyModelVariant.INT8_CONVROT,
) -> RuntimeSettings:
    return RuntimeSettings(
        environment=Environment.TEST,
        worker_backend=WorkerBackend.COMFY,
        comfy_model_variant=variant,
    )


def test_runtime_default_selects_current_fp8_baseline() -> None:
    settings = RuntimeSettings()

    assert settings.comfy_model_variant is ComfyModelVariant.FP8_SCALED


async def test_default_backend_preserves_four_mock_workers() -> None:
    app = create_app(
        settings=RuntimeSettings(environment=Environment.TEST),
        credential_store=_store(),
    )

    assert isinstance(app.state.worker, MockWorker)
    assert app.state.workflow_compiler is None
    assert app.state.comfy_client is None
    assert app.state.callback_broker is None
    async with app.router.lifespan_context(app):
        snapshot = await app.state.scheduler.snapshot()
        assert len(snapshot.workers) == 4
        assert all(worker.worker_id.startswith("mock-worker-") for worker in snapshot.workers)


async def test_recovery_monitor_requires_quiesce_nodes_and_health_before_idle() -> None:
    events: list[str] = []
    client = _FakeComfyClient(
        events,
        node_error=ComfyClientError(ComfyErrorCode.CAPABILITY_MISMATCH),
    )

    class Worker:
        state = WorkerState.OFFLINE

        async def health(self):
            events.append("health")
            self.state = WorkerState.IDLE

    class SchedulerProbe:
        def __init__(self) -> None:
            self.syncs: list[WorkerState] = []

        async def sync_executor_state(self, worker_id: str):
            assert worker_id == "comfy-worker-0"
            self.syncs.append(worker.state)

    worker = Worker()
    scheduler = SchedulerProbe()
    stop = asyncio.Event()
    task = asyncio.create_task(
        _comfy_recovery_monitor(
            client,  # type: ignore[arg-type]
            worker,  # type: ignore[arg-type]
            scheduler,  # type: ignore[arg-type]
            stop,
            "comfy-worker-0",
            poll_interval_seconds=0.001,
        )
    )
    for _ in range(100):
        if scheduler.syncs:
            break
        await asyncio.sleep(0.001)
    assert scheduler.syncs and scheduler.syncs[-1] is WorkerState.OFFLINE
    assert "health" not in events

    client.node_error = None
    for _ in range(100):
        if WorkerState.IDLE in scheduler.syncs:
            break
        await asyncio.sleep(0.001)
    assert scheduler.syncs[-1] is WorkerState.IDLE
    assert events.count("health") == 1
    stop.set()
    await task


async def test_comfy_backend_preflights_then_starts_one_worker_and_stops_safely() -> None:
    events: list[str] = []
    client = _FakeComfyClient(events)
    broker = _FakeBroker(events)
    asset_broker = _FakeBroker(events)
    app = create_app(
        settings=_comfy_settings(variant=ComfyModelVariant.FP8_SCALED),
        credential_store=_store(),
        comfy_client=client,  # type: ignore[arg-type]
        callback_broker=broker,  # type: ignore[arg-type]
        asset_broker=asset_broker,  # type: ignore[arg-type]
    )

    assert isinstance(app.state.worker, ComfyExecutorPool)
    assert isinstance(app.state.worker.executor_for("comfy-worker-0"), ComfyWorkerExecutor)
    assert app.state.workflow_compiler.model_variant is T2VModelVariant.FP8_SCALED
    assert app.state.workflow_compiler.callback_port == 9188
    async with app.router.lifespan_context(app):
        assert events == [
            "queue-clear",
            "interrupt",
            "queue-counts",
            "history-clear",
            "free",
            "require-node-types",
            "system-stats",
            "broker-start",
            "broker-start",
        ]
        assert broker.started and asset_broker.started
        snapshot = await app.state.scheduler.snapshot()
        assert len(snapshot.workers) == 1
        assert snapshot.workers[0].worker_id == "comfy-worker-0"
        assert snapshot.workers[0].state is WorkerState.IDLE

    assert events[-8:] == [
        "queue-clear",
        "interrupt",
        "queue-counts",
        "history-clear",
        "free",
        "broker-stop",
        "broker-stop",
        "client-close",
    ]
    assert not broker.started and not asset_broker.started


async def test_comfy_backend_preflights_and_routes_fixed_four_worker_topology() -> None:
    events: list[str] = []
    clients = tuple(_FakeComfyClient(events) for _ in range(4))
    broker = _FakeBroker(events)
    asset_broker = _FakeBroker(events)
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            worker_backend=WorkerBackend.COMFY,
            comfy_model_variant=ComfyModelVariant.FP8_SCALED,
            comfy_port=8188,
            comfy_worker_count=4,
        ),
        credential_store=_store(),
        comfy_clients=clients,  # type: ignore[arg-type]
        callback_broker=broker,  # type: ignore[arg-type]
        asset_broker=asset_broker,  # type: ignore[arg-type]
    )

    assert isinstance(app.state.worker, ComfyExecutorPool)
    assert app.state.worker.worker_ids == tuple(
        f"comfy-worker-{index}" for index in range(4)
    )
    assert len(app.state.comfy_clients) == 4
    assert len(app.state.comfy_executors) == 4
    async with app.router.lifespan_context(app):
        snapshot = await app.state.scheduler.snapshot()
        assert [worker.worker_id for worker in snapshot.workers] == [
            f"comfy-worker-{index}" for index in range(4)
        ]
        assert all(worker.state is WorkerState.IDLE for worker in snapshot.workers)
        assert events.count("require-node-types") == 4
        assert events.count("system-stats") == 4
        assert events.count("broker-start") == 2

    assert events.count("client-close") == 4
    assert events.count("broker-stop") == 2


def test_comfy_client_injection_must_match_fixed_worker_count() -> None:
    events: list[str] = []
    settings = RuntimeSettings(
        environment=Environment.TEST,
        worker_backend=WorkerBackend.COMFY,
        comfy_worker_count=4,
    )
    with pytest.raises(ValueError, match="topology"):
        create_app(
            settings=settings,
            credential_store=_store(),
            comfy_clients=tuple(_FakeComfyClient(events) for _ in range(3)),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="one injected"):
        create_app(
            settings=settings,
            credential_store=_store(),
            comfy_client=_FakeComfyClient(events),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("client", "expected_error"),
    [
        (
            _FakeComfyClient(
                [],
                node_error=ComfyClientError(ComfyErrorCode.CAPABILITY_MISMATCH),
            ),
            ComfyClientError,
        ),
        (
            _FakeComfyClient(
                [],
                stats=ComfySystemStats(
                    device_count=1,
                    cuda_device_count=0,
                    total_vram_bytes=0,
                    free_vram_bytes=0,
                ),
            ),
            RuntimeError,
        ),
    ],
)
async def test_comfy_startup_fails_closed_before_scheduler_accepts(
    client: _FakeComfyClient,
    expected_error: type[Exception],
) -> None:
    events = client.events
    broker = _FakeBroker(events)
    asset_broker = _FakeBroker(events)
    app = create_app(
        settings=_comfy_settings(),
        credential_store=_store(),
        comfy_client=client,  # type: ignore[arg-type]
        callback_broker=broker,  # type: ignore[arg-type]
        asset_broker=asset_broker,  # type: ignore[arg-type]
    )

    with pytest.raises(expected_error):
        async with app.router.lifespan_context(app):
            pytest.fail("an unready ComfyUI worker must never serve requests")

    assert "broker-start" not in events
    assert events[-2:] == ["broker-stop", "client-close"]
    snapshot = await app.state.scheduler.snapshot()
    assert snapshot.accepting is False
    assert all(worker.state is WorkerState.OFFLINE for worker in snapshot.workers)


def test_backend_and_model_are_strict_operator_enums_with_fixed_host() -> None:
    settings = load_runtime_settings(
        {
            "H3_WORKER_BACKEND": "comfy",
            "H3_COMFY_MODEL_VARIANT": "fp8_scaled",
            "H3_COMFY_PORT": "18188",
            "H3_COMFY_WORKER_COUNT": "4",
            # This key is intentionally outside the settings allowlist.  The
            # application always constructs the client with literal loopback.
            "H3_COMFY_HOST": "198.51.100.8",
        }
    )
    assert settings.worker_backend is WorkerBackend.COMFY
    assert settings.comfy_model_variant is ComfyModelVariant.FP8_SCALED
    assert settings.comfy_port == 18188
    assert settings.comfy_worker_count == 4
    assert "comfy_host" not in type(settings).model_fields

    with pytest.raises(SettingsError):
        load_runtime_settings({"H3_WORKER_BACKEND": "remote"})
    with pytest.raises(SettingsError):
        load_runtime_settings({"H3_COMFY_MODEL_VARIANT": "automatic"})
    with pytest.raises(SettingsError):
        load_runtime_settings({"H3_COMFY_WORKER_COUNT": "5"})


def test_production_cannot_silently_run_mock_workers() -> None:
    with pytest.raises(ValueError, match="requires the ComfyUI"):
        RuntimeSettings(
            environment=Environment.PRODUCTION,
            credentials_file=__import__("pathlib").Path("/run/credentials/tokens"),
            worker_backend=WorkerBackend.MOCK,
        )


def test_backend_specific_injections_cannot_cross_configuration_boundary() -> None:
    events: list[str] = []
    with pytest.raises(ValueError, match="require the ComfyUI backend"):
        create_app(
            settings=RuntimeSettings(environment=Environment.TEST),
            credential_store=_store(),
            comfy_client=_FakeComfyClient(events),  # type: ignore[arg-type]
        )


def test_result_store_injection_must_match_memory_configuration(
    tmp_path: Path,
) -> None:
    root = tmp_path / "results"
    root.mkdir(mode=0o700)
    root.chmod(0o700)

    with pytest.raises(ValueError, match="does not match runtime configuration"):
        create_app(
            settings=RuntimeSettings(environment=Environment.TEST),
            credential_store=_store(),
            result_store=PersistentResultStore(
                root,
                quota_bytes=1024,
                min_free_bytes=0,
            ),
        )


def test_result_store_injection_must_match_persistent_configuration(
    tmp_path: Path,
) -> None:
    root = tmp_path / "results"
    root.mkdir(mode=0o700)
    root.chmod(0o700)

    with pytest.raises(ValueError, match="does not match runtime configuration"):
        create_app(
            settings=RuntimeSettings(
                environment=Environment.TEST,
                result_storage_mode=ResultStorageMode.PERSISTENT,
                result_storage_directory=root,
            ),
            credential_store=_store(),
            result_store=MemoryResultStore(),
        )


@pytest.mark.parametrize("invalid_mode", ["memory", None, object()])
def test_result_store_injection_rejects_non_enum_mode(invalid_mode: object) -> None:
    class InvalidModeStore(MemoryResultStore):
        mode = invalid_mode  # type: ignore[assignment]

    with pytest.raises(ValueError, match="result store mode is invalid"):
        create_app(
            settings=RuntimeSettings(environment=Environment.TEST),
            credential_store=_store(),
            result_store=InvalidModeStore(),
        )


def test_result_store_injection_sanitizes_mode_property_failure() -> None:
    class RaisingModeStore(MemoryResultStore):
        @property
        def mode(self):
            raise RuntimeError("must not escape")

    with pytest.raises(ValueError, match="^result store mode is invalid$"):
        create_app(
            settings=RuntimeSettings(environment=Environment.TEST),
            credential_store=_store(),
            result_store=RaisingModeStore(),
        )


def test_result_storage_mode_is_a_strict_operator_enum() -> None:
    settings = load_runtime_settings(
        {
            "H3_RESULT_STORAGE_MODE": " PERSISTENT ",
            "H3_RESULT_STORAGE_DIRECTORY": "/srv/h3-final-results",
        }
    )
    assert settings.result_storage_mode is ResultStorageMode.PERSISTENT

    with pytest.raises(SettingsError):
        load_runtime_settings({"H3_RESULT_STORAGE_MODE": "disk"})


def test_memory_pressure_profile_is_strict_and_secret_free() -> None:
    settings = load_runtime_settings(
        {
            "H3_MEMORY_PRESSURE_AVAILABLE_BYTES": str(160 * 1024**3),
            "H3_MEMORY_CRITICAL_AVAILABLE_BYTES": str(96 * 1024**3),
            "H3_MEMORY_EMERGENCY_AVAILABLE_BYTES": str(64 * 1024**3),
            "H3_MEMORY_RECOVERY_HYSTERESIS_BYTES": str(16 * 1024**3),
            "H3_MEMORY_RECOVERY_SAMPLES": "3",
            "H3_MEMORY_PRESSURE_RESULT_TTL_SECONDS": "120",
            "H3_MEMORY_PRESSURE_LARGE_ASSET_BYTES": str(8 * 1024**2),
        }
    )
    assert settings.memory_pressure_available_bytes == 160 * 1024**3
    assert settings.memory_recovery_samples == 3
    assert settings.memory_pressure_result_ttl_seconds == 120

    with pytest.raises(SettingsError):
        load_runtime_settings(
            {
                "H3_MEMORY_PRESSURE_AVAILABLE_BYTES": str(64 * 1024**3),
                "H3_MEMORY_CRITICAL_AVAILABLE_BYTES": str(96 * 1024**3),
            }
        )
