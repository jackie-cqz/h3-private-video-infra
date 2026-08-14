from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.core.memory_pressure import (
    MemoryPressureController,
    MemoryPressureLevel,
    MemoryPressureThresholds,
    MemorySample,
    MemorySampleError,
    read_effective_memory_sample,
)


GIB = 1024**3


@dataclass
class Registry:
    ready: list[str] = field(default_factory=lambda: ["ready-old", "ready-new"])
    non_running: list[str] = field(
        default_factory=lambda: ["created", "queued", "ready-old", "ready-new"]
    )
    calls: list[tuple[object, ...]] = field(default_factory=list)

    async def set_result_ttl_cap(self, seconds: int | None) -> None:
        self.calls.append(("ttl-cap", seconds))

    async def tighten_ready_deadlines(self, *, max_remaining_seconds: int) -> int:
        self.calls.append(("tighten", max_remaining_seconds))
        return len(self.ready)

    async def oldest_ready_job_ids(self, *, limit: int) -> tuple[str, ...]:
        self.calls.append(("oldest", limit))
        return tuple(self.ready[:limit])

    async def non_running_job_ids(self) -> tuple[str, ...]:
        self.calls.append(("non-running",))
        return tuple(self.non_running)

    async def purge_if_non_running(self, job_id: str, *, reason: str) -> bool:
        self.calls.append(("purge", job_id, reason))
        return True


@dataclass
class Scheduler:
    calls: list[tuple[object, ...]] = field(default_factory=list)

    async def set_memory_admission(self, *, blocked: bool) -> None:
        self.calls.append(("admission", blocked))

    async def cancel_queued(self, job_id: str) -> bool:
        self.calls.append(("cancel", job_id))
        return job_id == "queued"


def thresholds() -> MemoryPressureThresholds:
    return MemoryPressureThresholds(
        minimum_effective_bytes=384 * GIB,
        pressure_available_bytes=160 * GIB,
        critical_available_bytes=96 * GIB,
        emergency_available_bytes=64 * GIB,
        recovery_hysteresis_bytes=16 * GIB,
        recovery_samples=2,
        pressure_result_ttl_seconds=120,
        pressure_large_asset_bytes=8 * 1024**2,
    )


@pytest.mark.parametrize(
    ("available_gib", "expected"),
    [
        (161, MemoryPressureLevel.NORMAL),
        (160, MemoryPressureLevel.PRESSURE),
        (96, MemoryPressureLevel.CRITICAL),
        (64, MemoryPressureLevel.EMERGENCY),
    ],
)
async def test_exact_watermark_boundaries_are_inclusive(
    available_gib: int,
    expected: MemoryPressureLevel,
) -> None:
    controller = MemoryPressureController(Registry(), Scheduler(), thresholds())
    snapshot = await controller.evaluate(
        MemorySample(500 * GIB, available_gib * GIB)
    )
    assert snapshot.level is expected


async def test_four_levels_apply_exact_actions_and_never_cancel_running() -> None:
    registry = Registry()
    scheduler = Scheduler()
    controller = MemoryPressureController(registry, scheduler, thresholds())

    normal = await controller.evaluate(MemorySample(500 * GIB, 200 * GIB))
    assert normal.level is MemoryPressureLevel.NORMAL
    assert controller.allows_new_jobs()
    assert controller.allows_asset_upload(32 * 1024**2)
    assert ("ttl-cap", None) in registry.calls

    registry.calls.clear()
    pressure = await controller.evaluate(MemorySample(500 * GIB, 150 * GIB))
    assert pressure.level is MemoryPressureLevel.PRESSURE
    assert controller.allows_new_jobs()
    assert controller.allows_asset_upload(8 * 1024**2)
    assert not controller.allows_asset_upload(8 * 1024**2 + 1)
    assert pressure.ready_deadlines_tightened == 2
    assert ("ttl-cap", 120) in registry.calls

    registry.calls.clear()
    critical = await controller.evaluate(MemorySample(500 * GIB, 90 * GIB))
    assert critical.level is MemoryPressureLevel.CRITICAL
    assert not controller.allows_new_jobs()
    assert critical.ready_results_purged == 1
    assert ("purge", "ready-old", "memory-critical") in registry.calls

    registry.calls.clear()
    emergency = await controller.evaluate(MemorySample(500 * GIB, 50 * GIB))
    assert emergency.level is MemoryPressureLevel.EMERGENCY
    assert emergency.non_running_jobs_purged == 4
    assert all(job_id not in {"running", "encoding"} for job_id in registry.non_running)
    assert ("cancel", "queued") in scheduler.calls


async def test_recovery_requires_hysteresis_and_consecutive_samples() -> None:
    controller = MemoryPressureController(Registry(), Scheduler(), thresholds())
    await controller.evaluate(MemorySample(500 * GIB, 50 * GIB))
    assert controller.level is MemoryPressureLevel.EMERGENCY

    # 79GiB is above the raw emergency threshold but below the 80GiB
    # recovery boundary; it must not flap.
    await controller.evaluate(MemorySample(500 * GIB, 79 * GIB))
    assert controller.level is MemoryPressureLevel.EMERGENCY
    await controller.evaluate(MemorySample(500 * GIB, 120 * GIB))
    assert controller.level is MemoryPressureLevel.EMERGENCY
    await controller.evaluate(MemorySample(500 * GIB, 120 * GIB))
    assert controller.level is MemoryPressureLevel.CRITICAL
    await controller.evaluate(MemorySample(500 * GIB, 180 * GIB))
    await controller.evaluate(MemorySample(500 * GIB, 180 * GIB))
    assert controller.level is MemoryPressureLevel.PRESSURE
    await controller.evaluate(MemorySample(500 * GIB, 200 * GIB))
    await controller.evaluate(MemorySample(500 * GIB, 200 * GIB))
    assert controller.level is MemoryPressureLevel.NORMAL


async def test_sampler_failure_fails_closed_to_emergency() -> None:
    def unavailable() -> MemorySample:
        raise OSError("private host detail")

    controller = MemoryPressureController(
        Registry(), Scheduler(), thresholds(), sampler=unavailable
    )
    snapshot = await controller.run_once()
    assert snapshot.level is MemoryPressureLevel.EMERGENCY
    assert snapshot.available_bytes == 0
    assert not controller.allows_new_jobs()


async def test_production_minimum_effective_memory_is_fail_closed() -> None:
    controller = MemoryPressureController(
        Registry(),
        Scheduler(),
        thresholds(),
        sampler=lambda: MemorySample(300 * GIB, 200 * GIB),
    )
    with pytest.raises(MemorySampleError, match="minimum effective"):
        await controller.initialize(enforce_minimum=True)


def test_cgroup_v2_limit_constrains_effective_available(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       524288000 kB\nMemAvailable:   419430400 kB\n",
        encoding="ascii",
    )
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    (cgroup / "memory.max").write_text(str(400 * GIB), encoding="ascii")
    (cgroup / "memory.current").write_text(str(260 * GIB), encoding="ascii")

    sample = read_effective_memory_sample(
        meminfo_path=meminfo,
        cgroup_root=cgroup,
    )

    assert sample.total_bytes == 400 * GIB
    assert sample.available_bytes == 140 * GIB


@pytest.mark.parametrize(
    "values",
    [
        (64, 96, 160, 160),
        (96, 96, 160, 384),
        (64, 160, 96, 384),
    ],
)
def test_threshold_order_is_strict(values: tuple[int, int, int, int]) -> None:
    emergency, critical, pressure, minimum = values
    with pytest.raises(ValueError, match="strictly ordered"):
        MemoryPressureThresholds(
            minimum_effective_bytes=minimum,
            pressure_available_bytes=pressure,
            critical_available_bytes=critical,
            emergency_available_bytes=emergency,
            recovery_hysteresis_bytes=1,
            recovery_samples=1,
            pressure_result_ttl_seconds=1,
            pressure_large_asset_bytes=1,
        )
