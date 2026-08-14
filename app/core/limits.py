"""Bounded in-memory rate and concurrency controls for one Gateway process."""

from __future__ import annotations

import asyncio
import math
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from app.core.errors import APIError, ErrorCode


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int
    remaining: int


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated_at: float


class TokenBucketLimiter:
    """Thread-safe, bounded token bucket keyed only by authenticated ``kid``."""

    __slots__ = (
        "_buckets",
        "_capacity",
        "_clock",
        "_lock",
        "_max_keys",
        "_refill_per_second",
    )

    def __init__(
        self,
        *,
        capacity: int,
        refill_per_second: float,
        max_keys: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity < 1 or not math.isfinite(refill_per_second) or refill_per_second <= 0:
            raise ValueError("invalid token bucket limits")
        if max_keys < 1:
            raise ValueError("invalid token bucket key limit")
        self._capacity = capacity
        self._refill_per_second = refill_per_second
        self._max_keys = max_keys
        self._clock = clock
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, kid: str, *, cost: int = 1) -> RateLimitDecision:
        if not kid or cost < 1 or cost > self._capacity:
            raise ValueError("invalid rate limit request")
        now = float(self._clock())
        if not math.isfinite(now):
            raise RuntimeError("monotonic clock is invalid")
        with self._lock:
            bucket = self._buckets.pop(kid, None)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._buckets.popitem(last=False)
                bucket = _Bucket(tokens=float(self._capacity), updated_at=now)
            else:
                elapsed = max(0.0, now - bucket.updated_at)
                bucket.tokens = min(
                    float(self._capacity),
                    bucket.tokens + elapsed * self._refill_per_second,
                )
                bucket.updated_at = now
            self._buckets[kid] = bucket

            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return RateLimitDecision(
                    allowed=True,
                    retry_after_seconds=0,
                    remaining=max(0, math.floor(bucket.tokens)),
                )
            retry_after = max(
                1,
                math.ceil((cost - bucket.tokens) / self._refill_per_second),
            )
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=retry_after,
                remaining=0,
            )

    def require(self, kid: str, *, cost: int = 1) -> RateLimitDecision:
        decision = self.check(kid, cost=cost)
        if not decision.allowed:
            raise APIError(
                ErrorCode.RATE_LIMITED,
                headers={"Retry-After": str(decision.retry_after_seconds)},
            )
        return decision

    def forget(self, kid: str) -> None:
        """Remove limiter state after a credential is retired."""

        with self._lock:
            self._buckets.pop(kid, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


class QuotaPhase(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"


@dataclass(frozen=True, slots=True)
class QuotaLease:
    """Opaque capability for one submitted job; never include it in logs."""

    lease_id: str
    owner_id: str
    kid: str


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    queued: int
    running: int
    submitted: int
    owner_count: int
    token_count: int


@dataclass(slots=True)
class _LeaseState:
    owner_id: str
    kid: str
    phase: QuotaPhase


class QuotaManager:
    """Atomically enforce queue, owner submission, and token running caps.

    All mutations use one ``asyncio.Lock`` and contain no ``await`` while the
    lock is held other than acquisition itself.  This keeps the scheduler and
    registry from observing partially updated counters.
    """

    __slots__ = (
        "_leases",
        "_lock",
        "_max_owner_submitted_jobs",
        "_max_queue_size",
        "_max_token_running_jobs",
        "_owner_submitted",
        "_queued",
        "_token_running",
    )

    def __init__(
        self,
        *,
        max_queue_size: int = 16,
        max_owner_submitted_jobs: int = 8,
        max_token_running_jobs: int = 4,
    ) -> None:
        if min(max_queue_size, max_owner_submitted_jobs, max_token_running_jobs) < 1:
            raise ValueError("quota limits must be positive")
        self._max_queue_size = max_queue_size
        self._max_owner_submitted_jobs = max_owner_submitted_jobs
        self._max_token_running_jobs = max_token_running_jobs
        self._lock = asyncio.Lock()
        self._leases: dict[str, _LeaseState] = {}
        self._owner_submitted: dict[str, int] = {}
        self._token_running: dict[str, int] = {}
        self._queued = 0

    async def reserve_submit(self, owner_id: str, kid: str) -> QuotaLease:
        if not owner_id or not kid:
            raise ValueError("quota identity is required")
        async with self._lock:
            if self._queued >= self._max_queue_size:
                raise APIError(ErrorCode.QUEUE_FULL, headers={"Retry-After": "1"})
            if self._owner_submitted.get(owner_id, 0) >= self._max_owner_submitted_jobs:
                raise APIError(ErrorCode.RATE_LIMITED, headers={"Retry-After": "1"})

            lease_id = secrets.token_urlsafe(24)
            while lease_id in self._leases:
                lease_id = secrets.token_urlsafe(24)
            self._leases[lease_id] = _LeaseState(owner_id, kid, QuotaPhase.QUEUED)
            self._owner_submitted[owner_id] = self._owner_submitted.get(owner_id, 0) + 1
            self._queued += 1
            return QuotaLease(lease_id, owner_id, kid)

    async def promote_to_running(self, lease: QuotaLease) -> bool:
        """Promote a queued lease if its token has a run slot.

        ``False`` is a normal scheduler condition; the lease remains queued.
        Repeating promotion for an already-running lease is idempotently true.
        """

        async with self._lock:
            state = self._verified_state(lease)
            if state.phase is QuotaPhase.RUNNING:
                return True
            if self._token_running.get(state.kid, 0) >= self._max_token_running_jobs:
                return False
            state.phase = QuotaPhase.RUNNING
            self._queued -= 1
            self._token_running[state.kid] = self._token_running.get(state.kid, 0) + 1
            return True

    async def release_submit(self, lease: QuotaLease) -> bool:
        """Release a lease from any phase; duplicate release is a no-op."""

        return await self.finish(lease)

    async def finish(self, lease: QuotaLease) -> bool:
        async with self._lock:
            state = self._leases.get(lease.lease_id)
            if state is None:
                return False
            self._verify_identity(lease, state)
            del self._leases[lease.lease_id]
            if state.phase is QuotaPhase.QUEUED:
                self._queued -= 1
            else:
                self._decrement(self._token_running, state.kid)
            self._decrement(self._owner_submitted, state.owner_id)
            return True

    async def snapshot(self) -> QuotaSnapshot:
        async with self._lock:
            running = sum(self._token_running.values())
            return QuotaSnapshot(
                queued=self._queued,
                running=running,
                submitted=len(self._leases),
                owner_count=len(self._owner_submitted),
                token_count=len(self._token_running),
            )

    async def clear(self) -> None:
        """Drop every in-memory reservation during graceful shutdown."""

        async with self._lock:
            self._leases.clear()
            self._owner_submitted.clear()
            self._token_running.clear()
            self._queued = 0

    def _verified_state(self, lease: QuotaLease) -> _LeaseState:
        state = self._leases.get(lease.lease_id)
        if state is None:
            raise RuntimeError("quota lease is no longer active")
        self._verify_identity(lease, state)
        return state

    @staticmethod
    def _verify_identity(lease: QuotaLease, state: _LeaseState) -> None:
        if lease.owner_id != state.owner_id or lease.kid != state.kid:
            raise RuntimeError("quota lease identity mismatch")

    @staticmethod
    def _decrement(counters: dict[str, int], key: str) -> None:
        remaining = counters[key] - 1
        if remaining:
            counters[key] = remaining
        else:
            del counters[key]


__all__ = [
    "QuotaLease",
    "QuotaManager",
    "QuotaPhase",
    "QuotaSnapshot",
    "RateLimitDecision",
    "TokenBucketLimiter",
]
