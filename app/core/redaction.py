"""Allowlist-only, short-lived observability without user content."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Final


_SAFE_SYMBOL: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SAFE_ERROR_CODE: Final[re.Pattern[str]] = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_TRANSITION: Final[re.Pattern[str]] = re.compile(
    r"^(CREATED|UPLOADING|QUEUED|RUNNING|ENCODING|READY|FAILED|CANCELLED|PURGED)"
    r"->(CREATED|UPLOADING|QUEUED|RUNNING|ENCODING|READY|FAILED|CANCELLED|PURGED)$"
)
_PEAK_VRAM_BUCKETS: Final[frozenset[str]] = frozenset(
    {"unknown", "lt_10g", "10_20g", "20_30g", "30_35g", "35_40g", "gte_40g"}
)


class UnsafeAuditValue(ValueError):
    """An attempted audit field is outside the content-safe schema."""


@dataclass(frozen=True, slots=True)
class SafeAuditEvent:
    timestamp: str
    service: str
    event: str
    worker_id: str | None = None
    state_transition: str | None = None
    duration_ms: int | None = None
    queue_depth: int | None = None
    error_code: str | None = None
    peak_vram_bucket: str | None = None

    def as_mapping(self) -> Mapping[str, str | int]:
        return MappingProxyType(
            {key: value for key, value in asdict(self).items() if value is not None}
        )


class InMemoryAuditHandler:
    """Thread-safe bounded ring; deliberately not a ``logging.Handler``."""

    __slots__ = ("_events", "_lock")

    def __init__(self, *, max_records: int = 2048) -> None:
        if max_records < 1 or max_records > 1_000_000:
            raise ValueError("invalid in-memory audit capacity")
        self._events: deque[SafeAuditEvent] = deque(maxlen=max_records)
        self._lock = threading.Lock()

    def append(self, event: SafeAuditEvent) -> None:
        if not isinstance(event, SafeAuditEvent):
            raise TypeError("only SafeAuditEvent instances are accepted")
        with self._lock:
            self._events.append(event)

    def snapshot(self) -> tuple[SafeAuditEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


def _safe_symbol(field: str, value: str) -> str:
    if _SAFE_SYMBOL.fullmatch(value) is None:
        raise UnsafeAuditValue(f"unsafe {field}")
    return value


def _safe_optional_nonnegative(field: str, value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2**63 - 1:
        raise UnsafeAuditValue(f"unsafe {field}")
    return value


class SafeAuditLogger:
    """Emit only PRD-approved fields to an in-memory ring.

    There is intentionally no generic message, mapping, exception, request,
    path, header, job id, media digest, or arbitrary ``extra`` argument.
    """

    __slots__ = ("_clock", "_handler", "_service")

    def __init__(
        self,
        service: str,
        handler: InMemoryAuditHandler,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._service = _safe_symbol("service", service)
        self._handler = handler
        self._clock = clock

    @property
    def handler(self) -> InMemoryAuditHandler:
        return self._handler

    def emit(
        self,
        event: str,
        *,
        worker_id: str | None = None,
        state_transition: str | None = None,
        duration_ms: int | None = None,
        queue_depth: int | None = None,
        error_code: str | None = None,
        peak_vram_bucket: str | None = None,
    ) -> SafeAuditEvent:
        event = _safe_symbol("event", event)
        if worker_id is not None:
            worker_id = _safe_symbol("worker_id", worker_id)
        if state_transition is not None and _SAFE_TRANSITION.fullmatch(state_transition) is None:
            raise UnsafeAuditValue("unsafe state_transition")
        duration_ms = _safe_optional_nonnegative("duration_ms", duration_ms)
        queue_depth = _safe_optional_nonnegative("queue_depth", queue_depth)
        if error_code is not None and _SAFE_ERROR_CODE.fullmatch(error_code) is None:
            raise UnsafeAuditValue("unsafe error_code")
        if peak_vram_bucket is not None and peak_vram_bucket not in _PEAK_VRAM_BUCKETS:
            raise UnsafeAuditValue("unsafe peak_vram_bucket")

        timestamp_value = float(self._clock())
        if not math.isfinite(timestamp_value):
            raise RuntimeError("audit clock is invalid")
        timestamp = (
            datetime.fromtimestamp(timestamp_value, timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        record = SafeAuditEvent(
            timestamp=timestamp,
            service=self._service,
            event=event,
            worker_id=worker_id,
            state_transition=state_transition,
            duration_ms=duration_ms,
            queue_depth=queue_depth,
            error_code=error_code,
            peak_vram_bucket=peak_vram_bucket,
        )
        self._handler.append(record)
        return record

    def report_error(self, trace_id: str, error_code: object) -> None:
        """Adapter for ``install_error_handlers``; trace_id is not retained."""

        del trace_id
        code = getattr(error_code, "value", error_code)
        self.emit("request-rejected", error_code=str(code))


def disable_unsafe_standard_logging() -> None:
    """Remove process-local handlers that could serialize requests/exceptions.

    Deployment must also start Uvicorn with ``access_log=False``.  This helper
    is process-local defense in depth, not a replacement for that setting.
    """

    logging.disable(2**31 - 1)
    root = logging.getLogger()
    root.handlers.clear()
    for name in tuple(logging.root.manager.loggerDict):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = False
        logger.disabled = True


def configure_safe_logging(
    service: str,
    *,
    max_records: int = 2048,
    disable_standard_logging: bool = True,
) -> SafeAuditLogger:
    """Create the sole application audit sink, backed only by a RAM ring."""

    if disable_standard_logging:
        disable_unsafe_standard_logging()
    return SafeAuditLogger(service, InMemoryAuditHandler(max_records=max_records))


__all__ = [
    "InMemoryAuditHandler",
    "SafeAuditEvent",
    "SafeAuditLogger",
    "UnsafeAuditValue",
    "configure_safe_logging",
    "disable_unsafe_standard_logging",
]
