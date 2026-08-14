"""Deterministic, pure-memory worker used by the M1 protocol loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol

from app.core.memory_store import BufferLimitExceeded
from app.core.result_store import ResultStorageError
from app.core.scheduler import RunLease, ScheduledJob


FailureStage = Literal["running", "encoding", "result"]


class MockWorkerRegistry(Protocol):
    async def mark_encoding(self, job_id: str, *, run_epoch: int) -> object: ...

    async def append_result_chunk(
        self,
        job_id: str,
        *,
        run_epoch: int,
        data: bytes,
    ) -> object: ...

    async def complete_result(
        self,
        job_id: str,
        *,
        run_epoch: int,
        metadata: dict[str, object] | None = None,
    ) -> object: ...

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> object: ...

    async def is_run_cancelled(self, job_id: str, *, run_epoch: int) -> bool: ...


@dataclass(frozen=True, slots=True)
class MockWorkerConfig:
    inference_delay_seconds: float = 0.01
    encoding_delay_seconds: float = 0.01
    chunk_delay_seconds: float = 0.0
    chunk_size_bytes: int = 64
    failure_stage: FailureStage | None = None

    def __post_init__(self) -> None:
        if min(
            self.inference_delay_seconds,
            self.encoding_delay_seconds,
            self.chunk_delay_seconds,
        ) < 0:
            raise ValueError("mock delays cannot be negative")
        if self.chunk_size_bytes < 1:
            raise ValueError("mock chunk size must be positive")


def _box(kind: bytes, payload: bytes) -> bytes:
    if len(kind) != 4:
        raise ValueError("ISO BMFF box type must contain four bytes")
    size = 8 + len(payload)
    return size.to_bytes(4, "big") + kind + payload


def _build_mock_mp4() -> bytes:
    """Return a tiny deterministic ISO BMFF-shaped payload.

    The Mock Worker proves transport, hashing, TTL and deletion semantics; it
    deliberately does not pretend to perform H.264 encoding.  M2 replaces this
    executor with the fixed ComfyUI/FFmpeg pipeline.
    """

    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    # A minimal movie header is enough for container-level signature checks.
    mvhd_payload = (
        b"\x00\x00\x00\x00"  # version and flags
        + (0).to_bytes(4, "big") * 2  # creation/modification time
        + (1000).to_bytes(4, "big")  # timescale
        + (1000).to_bytes(4, "big")  # duration
        + b"\x00\x01\x00\x00"  # rate 1.0
        + b"\x01\x00\x00\x00"  # volume 1.0 plus reserved
        + bytes(10)
        + bytes.fromhex(
            "000100000000000000000000"
            "000000000001000000000000"
            "000000000000000040000000"
        )
        + bytes(24)
        + (1).to_bytes(4, "big")
    )
    moov = _box(b"moov", _box(b"mvhd", mvhd_payload))
    mdat = _box(b"mdat", b"h3-private-m1-mock-video")
    return ftyp + moov + mdat


MOCK_MP4_BYTES = _build_mock_mp4()


class MockWorker:
    """Registry-backed mock executor with cancellable deterministic stages."""

    def __init__(
        self,
        registry: MockWorkerRegistry,
        *,
        config: MockWorkerConfig | None = None,
        payload: bytes = MOCK_MP4_BYTES,
    ) -> None:
        if not payload:
            raise ValueError("mock result payload cannot be empty")
        self._registry = registry
        self._config = config or MockWorkerConfig()
        self._payload = payload

    async def execute(
        self,
        job: ScheduledJob,
        *,
        worker_id: str,
        lease: RunLease,
    ) -> None:
        # ``worker_id`` is intentionally not copied into output bytes or error
        # details.  Registry assignment already records it for cancellation.
        del worker_id
        stage: FailureStage = "running"
        try:
            if not await self._pause_or_continue(
                lease,
                self._config.inference_delay_seconds,
                job.job_id,
            ):
                return
            if self._config.failure_stage == "running":
                await self._fail(job.job_id, lease.run_epoch, "GENERATION_FAILED")
                return

            if await self._is_cancelled(job.job_id, lease):
                return
            await self._registry.mark_encoding(job.job_id, run_epoch=lease.run_epoch)
            stage = "encoding"

            if not await self._pause_or_continue(
                lease,
                self._config.encoding_delay_seconds,
                job.job_id,
            ):
                return
            if self._config.failure_stage == "encoding":
                await self._fail(job.job_id, lease.run_epoch, "ENCODING_FAILED")
                return

            for offset in range(0, len(self._payload), self._config.chunk_size_bytes):
                if await self._is_cancelled(job.job_id, lease):
                    return
                chunk = self._payload[offset : offset + self._config.chunk_size_bytes]
                await self._registry.append_result_chunk(
                    job.job_id,
                    run_epoch=lease.run_epoch,
                    data=chunk,
                )
                if not await self._pause_or_continue(
                    lease,
                    self._config.chunk_delay_seconds,
                    job.job_id,
                ):
                    return

            stage = "result"
            if self._config.failure_stage == "result":
                await self._fail(job.job_id, lease.run_epoch, "RESULT_TOO_LARGE")
                return
            if await self._is_cancelled(job.job_id, lease):
                return
            await self._registry.complete_result(
                job.job_id,
                run_epoch=lease.run_epoch,
                metadata={
                    "fps": 24,
                    "container": "mp4",
                    "video_codec": "h264",
                },
            )
        except asyncio.CancelledError:
            lease.cancel_event.set()
            raise
        except BufferLimitExceeded:
            if not await self._is_cancelled(job.job_id, lease):
                try:
                    await self._fail(job.job_id, lease.run_epoch, "RESULT_TOO_LARGE")
                except Exception:
                    pass
        except ResultStorageError:
            if not await self._is_cancelled(job.job_id, lease):
                try:
                    await self._fail(
                        job.job_id,
                        lease.run_epoch,
                        "RESULT_STORAGE_FAILED",
                    )
                except Exception:
                    pass
        except Exception:
            if not await self._is_cancelled(job.job_id, lease):
                error_code = "ENCODING_FAILED" if stage != "running" else "GENERATION_FAILED"
                try:
                    await self._fail(job.job_id, lease.run_epoch, error_code)
                except Exception:
                    # A concurrent DELETE may make the run lease stale.  The
                    # registry owns that race; the worker must never resurrect it.
                    pass

    async def _is_cancelled(self, job_id: str, lease: RunLease) -> bool:
        if lease.cancel_event.is_set():
            return True
        try:
            return await self._registry.is_run_cancelled(
                job_id,
                run_epoch=lease.run_epoch,
            )
        except Exception:
            # Losing the authoritative lease check is fail-closed: do not append
            # or publish a result whose ownership can no longer be established.
            lease.cancel_event.set()
            return True

    async def _pause_or_continue(
        self,
        lease: RunLease,
        delay: float,
        job_id: str,
    ) -> bool:
        if await self._is_cancelled(job_id, lease):
            return False
        if delay == 0:
            await asyncio.sleep(0)
            return not await self._is_cancelled(job_id, lease)
        try:
            await asyncio.wait_for(lease.cancel_event.wait(), timeout=delay)
            return False
        except TimeoutError:
            return not await self._is_cancelled(job_id, lease)

    async def _fail(self, job_id: str, run_epoch: int, error_code: str) -> None:
        await self._registry.fail_job(
            job_id,
            run_epoch=run_epoch,
            error_code=error_code,
        )


__all__ = [
    "FailureStage",
    "MOCK_MP4_BYTES",
    "MockWorker",
    "MockWorkerConfig",
    "MockWorkerRegistry",
]
