#!/usr/bin/env python3
"""Report the content-free DEC-017 effective-memory qualification snapshot."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import RuntimeSettings
from app.core.memory_pressure import MemoryPressureThresholds
from app.core.memory_pressure import MemorySampleError, read_effective_memory_sample


GIB = 1024**3


def main() -> int:
    settings = RuntimeSettings()
    thresholds = MemoryPressureThresholds(
        minimum_effective_bytes=settings.memory_minimum_effective_bytes,
        pressure_available_bytes=settings.memory_pressure_available_bytes,
        critical_available_bytes=settings.memory_critical_available_bytes,
        emergency_available_bytes=settings.memory_emergency_available_bytes,
        recovery_hysteresis_bytes=settings.memory_recovery_hysteresis_bytes,
        recovery_samples=settings.memory_recovery_samples,
        pressure_result_ttl_seconds=settings.memory_pressure_result_ttl_seconds,
        pressure_large_asset_bytes=settings.memory_pressure_large_asset_bytes,
    )
    try:
        sample = read_effective_memory_sample()
        if sample.total_bytes < thresholds.minimum_effective_bytes:
            raise MemorySampleError("minimum effective memory is unavailable")
    except Exception:
        print("M4_MEMORY_PROFILE_FAILED")
        return 78

    # The raw classifier is pure and does not need live Registry/Scheduler
    # instances for this read-only operator probe.
    available = sample.available_bytes
    if available <= thresholds.emergency_available_bytes:
        level = "EMERGENCY"
    elif available <= thresholds.critical_available_bytes:
        level = "CRITICAL"
    elif available <= thresholds.pressure_available_bytes:
        level = "PRESSURE"
    else:
        level = "NORMAL"
    print(
        json.dumps(
            {
                "status": "PASS",
                "effective_total_gib": round(sample.total_bytes / GIB, 2),
                "effective_available_gib": round(sample.available_bytes / GIB, 2),
                "level": level,
                "thresholds_gib": {
                    "minimum": thresholds.minimum_effective_bytes // GIB,
                    "pressure": thresholds.pressure_available_bytes // GIB,
                    "critical": thresholds.critical_available_bytes // GIB,
                    "emergency": thresholds.emergency_available_bytes // GIB,
                    "hysteresis": thresholds.recovery_hysteresis_bytes // GIB,
                },
                "recovery_samples": thresholds.recovery_samples,
                "pressure_ready_ttl_seconds": (
                    thresholds.pressure_result_ttl_seconds
                ),
                "swap_capacity_counted": False,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
