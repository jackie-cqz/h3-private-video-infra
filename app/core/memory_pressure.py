"""Cgroup-aware host memory pressure policy for the single Gateway process.

The controller keeps identity-free aggregate state only.  It deliberately
ignores swap capacity: swap is not a valid pressure relief mechanism for the
private service and is rejected separately by the production startup gate.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class MemoryPressureLevel(StrEnum):
    NORMAL = "NORMAL"
    PRESSURE = "PRESSURE"
    CRITICAL = "CRITICAL"
    EMERGENCY = "EMERGENCY"


_SEVERITY = {
    MemoryPressureLevel.NORMAL: 0,
    MemoryPressureLevel.PRESSURE: 1,
    MemoryPressureLevel.CRITICAL: 2,
    MemoryPressureLevel.EMERGENCY: 3,
}


class MemorySampleError(RuntimeError):
    """The effective-memory boundary could not be read safely."""


@dataclass(frozen=True, slots=True)
class MemorySample:
    total_bytes: int
    available_bytes: int

    def __post_init__(self) -> None:
        if self.total_bytes <= 0 or not 0 <= self.available_bytes <= self.total_bytes:
            raise ValueError("memory sample is invalid")


@dataclass(frozen=True, slots=True)
class MemoryPressureThresholds:
    minimum_effective_bytes: int
    pressure_available_bytes: int
    critical_available_bytes: int
    emergency_available_bytes: int
    recovery_hysteresis_bytes: int
    recovery_samples: int
    pressure_result_ttl_seconds: int
    pressure_large_asset_bytes: int

    def __post_init__(self) -> None:
        if not (
            0 < self.emergency_available_bytes
            < self.critical_available_bytes
            < self.pressure_available_bytes
            < self.minimum_effective_bytes
        ):
            raise ValueError("memory pressure thresholds are not strictly ordered")
        if not 0 < self.recovery_hysteresis_bytes < self.emergency_available_bytes:
            raise ValueError("memory pressure hysteresis is invalid")
        if self.recovery_samples < 1:
            raise ValueError("memory pressure recovery sample count is invalid")
        if self.pressure_result_ttl_seconds < 1:
            raise ValueError("pressure result TTL is invalid")
        if self.pressure_large_asset_bytes < 1:
            raise ValueError("pressure asset threshold is invalid")


@dataclass(frozen=True, slots=True)
class MemoryPressureSnapshot:
    level: MemoryPressureLevel
    total_bytes: int
    available_bytes: int
    ready_deadlines_tightened: int = 0
    ready_results_purged: int = 0
    non_running_jobs_purged: int = 0
    cleanup_failures: int = 0


class PressureRegistry(Protocol):
    async def set_result_ttl_cap(self, seconds: int | None) -> None: ...

    async def tighten_ready_deadlines(
        self, *, max_remaining_seconds: int
    ) -> int: ...

    async def oldest_ready_job_ids(self, *, limit: int) -> tuple[str, ...]: ...

    async def non_running_job_ids(self) -> tuple[str, ...]: ...

    async def purge_if_non_running(self, job_id: str, *, reason: str) -> bool: ...


class PressureScheduler(Protocol):
    async def set_memory_admission(self, *, blocked: bool) -> None: ...

    async def cancel_queued(self, job_id: str) -> bool: ...


def _parse_meminfo(path: Path) -> tuple[int, int]:
    try:
        fields: dict[str, int] = {}
        for line in path.read_text(encoding="ascii").splitlines():
            key, separator, remainder = line.partition(":")
            if not separator:
                continue
            parts = remainder.strip().split()
            if len(parts) == 2 and parts[1] == "kB":
                fields[key] = int(parts[0], 10) * 1024
        total = fields["MemTotal"]
        available = fields["MemAvailable"]
    except (OSError, KeyError, UnicodeError, ValueError):
        raise MemorySampleError("host memory boundary is unavailable") from None
    if total <= 0 or not 0 <= available <= total:
        raise MemorySampleError("host memory boundary is invalid")
    return total, available


def _read_cgroup_value(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if raw == "max":
        return None
    try:
        value = int(raw, 10)
    except ValueError:
        raise MemorySampleError("cgroup memory boundary is invalid") from None
    if value < 0:
        raise MemorySampleError("cgroup memory boundary is invalid")
    return value


def read_effective_memory_sample(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> MemorySample:
    """Return host availability constrained by a finite cgroup-v2 limit."""

    host_total, host_available = _parse_meminfo(meminfo_path)
    limit = _read_cgroup_value(cgroup_root / "memory.max")
    current = _read_cgroup_value(cgroup_root / "memory.current")
    if limit is None:
        return MemorySample(host_total, host_available)
    if current is None:
        raise MemorySampleError("cgroup memory usage is unavailable")
    effective_total = min(host_total, limit)
    effective_available = min(host_available, max(0, limit - current))
    if effective_total <= 0:
        raise MemorySampleError("effective memory boundary is invalid")
    return MemorySample(effective_total, min(effective_total, effective_available))


class MemoryPressureController:
    """Apply deterministic admission, TTL and cleanup actions per watermark."""

    def __init__(
        self,
        registry: PressureRegistry,
        scheduler: PressureScheduler,
        thresholds: MemoryPressureThresholds,
        *,
        sampler: Callable[[], MemorySample] = read_effective_memory_sample,
    ) -> None:
        self._registry = registry
        self._scheduler = scheduler
        self._thresholds = thresholds
        self._sampler = sampler
        self._level = MemoryPressureLevel.NORMAL
        self._last_sample: MemorySample | None = None
        self._recovery_streak = 0
        self._lock = asyncio.Lock()

    @property
    def level(self) -> MemoryPressureLevel:
        return self._level

    @property
    def result_ttl_seconds(self) -> int | None:
        if self._level is MemoryPressureLevel.NORMAL:
            return None
        return self._thresholds.pressure_result_ttl_seconds

    def allows_new_jobs(self) -> bool:
        return self._level in {
            MemoryPressureLevel.NORMAL,
            MemoryPressureLevel.PRESSURE,
        }

    def allows_asset_upload(self, content_length: int) -> bool:
        if content_length < 1:
            return False
        if self._level is MemoryPressureLevel.NORMAL:
            return True
        if self._level is MemoryPressureLevel.PRESSURE:
            return content_length <= self._thresholds.pressure_large_asset_bytes
        return False

    async def initialize(self, *, enforce_minimum: bool) -> MemoryPressureSnapshot:
        # The sampler reads three tiny procfs/cgroup files. Keeping it on the
        # event-loop thread avoids Python 3.13 executor completion races and
        # has a bounded, non-disk I/O surface.
        try:
            sample = self._sampler()
        except MemorySampleError:
            raise
        except Exception:
            raise MemorySampleError(
                "effective memory boundary is unavailable"
            ) from None
        if enforce_minimum and sample.total_bytes < self._thresholds.minimum_effective_bytes:
            raise MemorySampleError("minimum effective memory is unavailable")
        return await self.evaluate(sample)

    async def run_once(self) -> MemoryPressureSnapshot:
        try:
            sample = self._sampler()
        except Exception:
            # Monitoring failure must stop admission and clear reclaimable
            # content; it must never silently remain NORMAL.
            previous = self._last_sample
            total = previous.total_bytes if previous is not None else 1
            sample = MemorySample(total, 0)
        return await self.evaluate(sample)

    async def evaluate(self, sample: MemorySample) -> MemoryPressureSnapshot:
        async with self._lock:
            self._last_sample = sample
            self._advance_level(sample.available_bytes)
            await self._scheduler.set_memory_admission(
                blocked=self._level in {
                    MemoryPressureLevel.CRITICAL,
                    MemoryPressureLevel.EMERGENCY,
                }
            )

            tightened = ready_purged = non_running_purged = failures = 0
            ttl_cap = (
                None
                if self._level is MemoryPressureLevel.NORMAL
                else self._thresholds.pressure_result_ttl_seconds
            )
            try:
                await self._registry.set_result_ttl_cap(ttl_cap)
            except Exception:
                failures += 1
            if ttl_cap is not None:
                try:
                    tightened = await self._registry.tighten_ready_deadlines(
                        max_remaining_seconds=ttl_cap
                    )
                except Exception:
                    failures += 1

            if self._level is MemoryPressureLevel.CRITICAL:
                try:
                    candidates = await self._registry.oldest_ready_job_ids(limit=1)
                except Exception:
                    candidates = ()
                    failures += 1
                for job_id in candidates:
                    try:
                        if await self._registry.purge_if_non_running(
                            job_id, reason="memory-critical"
                        ):
                            ready_purged += 1
                    except Exception:
                        failures += 1

            if self._level is MemoryPressureLevel.EMERGENCY:
                try:
                    candidates = await self._registry.non_running_job_ids()
                except Exception:
                    candidates = ()
                    failures += 1
                for job_id in candidates:
                    try:
                        await self._scheduler.cancel_queued(job_id)
                        if await self._registry.purge_if_non_running(
                            job_id, reason="memory-emergency"
                        ):
                            non_running_purged += 1
                    except Exception:
                        failures += 1

            return MemoryPressureSnapshot(
                level=self._level,
                total_bytes=sample.total_bytes,
                available_bytes=sample.available_bytes,
                ready_deadlines_tightened=tightened,
                ready_results_purged=ready_purged,
                non_running_jobs_purged=non_running_purged,
                cleanup_failures=failures,
            )

    def _advance_level(self, available: int) -> None:
        target = self._raw_level(available)
        current_severity = _SEVERITY[self._level]
        target_severity = _SEVERITY[target]
        if target_severity >= current_severity:
            self._level = target
            self._recovery_streak = 0
            return

        recovery_boundary = {
            MemoryPressureLevel.PRESSURE: (
                self._thresholds.pressure_available_bytes
                + self._thresholds.recovery_hysteresis_bytes
            ),
            MemoryPressureLevel.CRITICAL: (
                self._thresholds.critical_available_bytes
                + self._thresholds.recovery_hysteresis_bytes
            ),
            MemoryPressureLevel.EMERGENCY: (
                self._thresholds.emergency_available_bytes
                + self._thresholds.recovery_hysteresis_bytes
            ),
        }[self._level]
        if available < recovery_boundary:
            self._recovery_streak = 0
            return
        self._recovery_streak += 1
        if self._recovery_streak < self._thresholds.recovery_samples:
            return
        self._recovery_streak = 0
        self._level = {
            MemoryPressureLevel.PRESSURE: MemoryPressureLevel.NORMAL,
            MemoryPressureLevel.CRITICAL: MemoryPressureLevel.PRESSURE,
            MemoryPressureLevel.EMERGENCY: MemoryPressureLevel.CRITICAL,
        }[self._level]

    def _raw_level(self, available: int) -> MemoryPressureLevel:
        if available <= self._thresholds.emergency_available_bytes:
            return MemoryPressureLevel.EMERGENCY
        if available <= self._thresholds.critical_available_bytes:
            return MemoryPressureLevel.CRITICAL
        if available <= self._thresholds.pressure_available_bytes:
            return MemoryPressureLevel.PRESSURE
        return MemoryPressureLevel.NORMAL


__all__ = [
    "MemoryPressureController",
    "MemoryPressureLevel",
    "MemoryPressureSnapshot",
    "MemoryPressureThresholds",
    "MemorySample",
    "MemorySampleError",
    "read_effective_memory_sample",
]
