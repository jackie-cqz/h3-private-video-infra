"""Atomic job lifecycle with RAM-only inputs and selectable final-result storage."""

from __future__ import annotations

import asyncio
import hmac
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping
from uuid import uuid4

from app.core.memory_store import (
    AssetSlot,
    AssetState,
    AssetUpload,
    BufferLimitExceeded,
    EventHub,
    EventSubscription,
    ResourceClosed,
    wipe_buffers,
    wipe_bytearray,
)
from app.core.result_store import (
    MemoryResultStore,
    ResultReader,
    ResultResource,
    ResultSink,
    ResultStorageError,
    ResultStore,
)


class RegistryError(RuntimeError):
    """Base class for content-free lifecycle errors."""


class JobNotFound(RegistryError):
    pass


class JobGone(RegistryError):
    pass


class InvalidJobState(RegistryError):
    pass


class IdempotencyConflict(RegistryError):
    pass


class AssetNotFound(RegistryError):
    pass


class AssetIncomplete(RegistryError):
    pass


class AssetAlreadyVerified(RegistryError):
    pass


class AckMismatch(RegistryError):
    pass


class JobState(StrEnum):
    CREATED = "CREATED"
    UPLOADING = "UPLOADING"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    ENCODING = "ENCODING"
    READY = "READY"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    PURGED = "PURGED"


@dataclass(frozen=True, slots=True)
class AssetView:
    asset_id: str
    role: str
    state: AssetState
    size: int


@dataclass(frozen=True, slots=True)
class ResultView:
    size: int
    sha256: str
    metadata: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    job_id: str
    owner_id: str
    state: JobState
    mode: str
    params: Mapping[str, Any]
    assets: tuple[AssetView, ...]
    queue_seq: int | None
    progress: Mapping[str, int | str] | None
    error_code: str | None
    result: ResultView | None
    expires_in_seconds: int | None


@dataclass(frozen=True, slots=True)
class CreateOutcome:
    job: JobSnapshot
    replayed: bool


@dataclass(frozen=True, slots=True)
class Submission:
    enqueue_token: str
    queue_seq: int
    state: JobState


@dataclass(slots=True)
class RunLease:
    run_epoch: int
    cancel_event: asyncio.Event
    mode: str
    prompt: str = field(repr=False)
    params: Mapping[str, Any] = field(repr=False)
    assets: dict[str, bytearray] = field(default_factory=dict, repr=False)

    def take_asset(self, role: str) -> bytearray:
        """Transfer one verified asset to a one-time Worker capability."""

        if not isinstance(role, str) or not role:
            raise ValueError("asset role is invalid")
        try:
            return self.assets.pop(role)
        except KeyError:
            raise ResourceClosed("required asset is unavailable") from None

    def clear_sensitive(self) -> None:
        """Drop Gateway references after the Worker accepted the prompt."""

        self.prompt = ""
        self.params = MappingProxyType({})
        for buffer in self.assets.values():
            wipe_bytearray(buffer)
        self.assets.clear()


@dataclass(frozen=True, slots=True)
class AckOutcome:
    job_id: str
    state: JobState = JobState.PURGED
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class DeleteOutcome:
    job_id: str
    previous_state: JobState
    running: bool


@dataclass(frozen=True, slots=True)
class SweepReport:
    results_expired: int = 0
    inactive_jobs_purged: int = 0
    terminal_jobs_purged: int = 0
    tombstones_removed: int = 0


@dataclass(slots=True)
class _Tombstone:
    owner_id: str
    expires_at: float


class _Job:
    __slots__ = (
        "job_id",
        "owner_id",
        "mode",
        "prompt",
        "params",
        "assets",
        "asset_roles",
        "state",
        "created_at",
        "updated_at",
        "queue_seq",
        "enqueue_token",
        "worker_id",
        "run_epoch",
        "cancel_event",
        "progress",
        "error_code",
        "terminal_purge_at",
        "cleanup_pending",
        "purge_pending",
        "purge_reason",
        "result_accumulator",
        "result_blob",
        "result_ready_at",
        "result_deadline",
        "last_access_at",
        "events",
        "idempotency_key",
        "closed",
        "lock",
    )

    def __init__(
        self,
        *,
        job_id: str,
        owner_id: str,
        mode: str,
        prompt: str,
        params: Mapping[str, Any],
        asset_limits: Mapping[str, int],
        now: float,
        event_buffer_bytes: int,
        idempotency_key: str | None,
    ) -> None:
        self.job_id = job_id
        self.owner_id = owner_id
        self.mode = mode
        self.prompt: bytearray | None = bytearray(prompt.encode("utf-8"))
        self.params: Mapping[str, Any] = MappingProxyType(dict(params))
        self.assets: dict[str, AssetSlot] = {}
        self.asset_roles: dict[str, str] = {}
        for role, limit in asset_limits.items():
            asset_id = secrets.token_urlsafe(18)
            self.assets[asset_id] = AssetSlot(asset_id, max_bytes=limit)
            self.asset_roles[asset_id] = role
        self.state = JobState.CREATED
        self.created_at = now
        self.updated_at = now
        self.queue_seq: int | None = None
        self.enqueue_token: str | None = None
        self.worker_id: str | None = None
        self.run_epoch = 0
        self.cancel_event: asyncio.Event | None = None
        self.progress: dict[str, int | str] | None = None
        self.error_code: str | None = None
        self.terminal_purge_at: float | None = None
        self.cleanup_pending = False
        self.purge_pending = False
        self.purge_reason: str | None = None
        self.result_accumulator: ResultSink | None = None
        self.result_blob: ResultResource | None = None
        self.result_ready_at: float | None = None
        self.result_deadline: float | None = None
        self.last_access_at: float | None = None
        self.events = EventHub(max_bytes=event_buffer_bytes)
        self.idempotency_key = idempotency_key
        self.closed = False
        self.lock = asyncio.Lock()
        self.events.publish("state", {"state": JobState.CREATED.value})


class JobRegistry:
    """Own RAM job state and coordinate the deployment-selected result store."""

    def __init__(
        self,
        *,
        result_ttl_seconds: int = 600,
        tombstone_ttl_seconds: int = 30,
        terminal_ttl_seconds: int = 30,
        inactive_ttl_seconds: int = 300,
        max_result_bytes: int = 512 * 1024 * 1024,
        max_result_readers: int = 4,
        event_buffer_bytes: int = 1024 * 1024,
        clock: callable = time.monotonic,
        result_store: ResultStore | None = None,
    ) -> None:
        if min(
            result_ttl_seconds,
            tombstone_ttl_seconds,
            terminal_ttl_seconds,
            inactive_ttl_seconds,
            max_result_bytes,
            max_result_readers,
            event_buffer_bytes,
        ) <= 0:
            raise ValueError("registry limits must be positive")
        self._result_ttl = float(result_ttl_seconds)
        self._result_ttl_cap: float | None = None
        self._tombstone_ttl = float(tombstone_ttl_seconds)
        self._terminal_ttl = float(terminal_ttl_seconds)
        self._inactive_ttl = float(inactive_ttl_seconds)
        self._max_result_bytes = max_result_bytes
        self._max_result_readers = max_result_readers
        self._event_buffer_bytes = event_buffer_bytes
        self._clock = clock
        self._result_store = result_store or MemoryResultStore()
        self._jobs: dict[str, _Job] = {}
        self._tombstones: dict[str, _Tombstone] = {}
        self._idempotency: dict[tuple[str, str], tuple[bytes, str]] = {}
        self._map_lock = asyncio.Lock()
        self._closed = False

    async def create_job(
        self,
        owner_id: str,
        *,
        mode: str,
        prompt: str,
        params: Mapping[str, Any],
        asset_limits: Mapping[str, int] | None = None,
        idempotency_key: str | None = None,
        request_fingerprint: bytes | None = None,
    ) -> CreateOutcome:
        if self._closed:
            raise ResourceClosed("registry is draining")
        if not owner_id or mode not in {"t2v", "i2v"}:
            raise ValueError("invalid job identity or mode")
        if idempotency_key is not None and request_fingerprint is None:
            raise ValueError("idempotent requests require a fingerprint")
        key = None if idempotency_key is None else (owner_id, idempotency_key)
        now = float(self._clock())
        replay_job: _Job | None = None
        created_job: _Job | None = None
        async with self._map_lock:
            if self._closed:
                raise ResourceClosed("registry is draining")
            if key is not None and key in self._idempotency:
                known_fingerprint, known_job_id = self._idempotency[key]
                if not hmac.compare_digest(known_fingerprint, request_fingerprint or b""):
                    raise IdempotencyConflict("idempotency key was reused")
                known = self._jobs.get(known_job_id)
                if known is not None and not known.closed:
                    replay_job = known
                else:
                    self._idempotency.pop(key, None)

            if replay_job is not None:
                pass
            else:
                job_id = str(uuid4())
                while job_id in self._jobs or job_id in self._tombstones:
                    job_id = str(uuid4())
                job = _Job(
                    job_id=job_id,
                    owner_id=owner_id,
                    mode=mode,
                    prompt=prompt,
                    params=params,
                    asset_limits=asset_limits or {},
                    now=now,
                    event_buffer_bytes=self._event_buffer_bytes,
                    idempotency_key=idempotency_key,
                )
                self._jobs[job_id] = job
                created_job = job
                if key is not None:
                    self._idempotency[key] = (bytes(request_fingerprint or b""), job_id)

        if replay_job is not None:
            async with replay_job.lock:
                if not replay_job.closed:
                    return CreateOutcome(self._snapshot(replay_job, now), True)
            # A concurrent purge clears the idempotency entry.  Retry against
            # the map after releasing the old job lock so the create does not
            # expose a transient 500/410 race.
            return await self.create_job(
                owner_id,
                mode=mode,
                prompt=prompt,
                params=params,
                asset_limits=asset_limits,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
        assert created_job is not None
        return CreateOutcome(self._snapshot(created_job, now), False)

    async def get_owned(self, owner_id: str, job_id: str) -> JobSnapshot:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            if job.closed:
                raise JobGone("job was purged")
            if job.purge_pending and job.purge_reason in {
                "ttl",
                "inactive-ttl",
                "terminal-ttl",
            }:
                await self._purge_locked(
                    job,
                    reason=job.purge_reason or "lifecycle-retry",
                )
                raise JobGone("job was purged")
            now = float(self._clock())
            if self._result_expired(job, now):
                await self._purge_locked(job, reason="ttl")
                raise JobGone("job result expired")
            return self._snapshot(job, now)

    async def begin_asset_upload(
        self,
        owner_id: str,
        job_id: str,
        asset_id: str,
        *,
        content_length: int,
        expected_sha256: str,
    ) -> AssetUpload:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            self._require_open(job)
            if job.state not in {JobState.CREATED, JobState.UPLOADING}:
                raise InvalidJobState("job cannot accept an upload")
            slot = job.assets.get(asset_id)
            if slot is None:
                raise AssetNotFound("asset slot does not exist")
            if slot.verified:
                raise AssetAlreadyVerified("asset slot is already verified")
            upload = slot.begin_upload(
                content_length=content_length,
                expected_sha256=expected_sha256,
            )
            job.state = JobState.UPLOADING
            job.updated_at = float(self._clock())
            job.events.publish("state", {"state": JobState.UPLOADING.value})
            return upload

    async def commit_asset_upload(
        self,
        owner_id: str,
        job_id: str,
        asset_id: str,
        upload: AssetUpload,
    ) -> AssetView:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            self._require_open(job)
            slot = job.assets.get(asset_id)
            if slot is None:
                upload.cancel()
                raise AssetNotFound("asset slot does not exist")
            snapshot = slot.commit(upload)
            job.state = (
                JobState.UPLOADING
                if any(candidate.receiving for candidate in job.assets.values())
                else JobState.CREATED
            )
            job.updated_at = float(self._clock())
            job.events.publish("state", {"state": job.state.value})
            return AssetView(
                asset_id=asset_id,
                role=job.asset_roles[asset_id],
                state=snapshot.state,
                size=snapshot.size,
            )

    async def abort_asset_upload(
        self,
        owner_id: str,
        job_id: str,
        asset_id: str,
        upload: AssetUpload,
    ) -> None:
        try:
            job = await self._owned_job(owner_id, job_id)
        except RegistryError:
            upload.cancel()
            return
        async with job.lock:
            slot = job.assets.get(asset_id)
            if slot is None or job.closed:
                upload.cancel()
                return
            slot.abort(upload)
            if job.state is JobState.UPLOADING:
                next_state = (
                    JobState.UPLOADING
                    if any(candidate.receiving for candidate in job.assets.values())
                    else JobState.CREATED
                )
                if next_state is not job.state:
                    job.state = next_state
                    job.updated_at = float(self._clock())
                    job.events.publish("state", {"state": next_state.value})

    async def submit_job(
        self,
        owner_id: str,
        job_id: str,
        *,
        queue_seq: int | None = None,
    ) -> Submission:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            self._require_open(job)
            if job.state is JobState.QUEUED and job.enqueue_token is not None:
                return Submission(job.enqueue_token, job.queue_seq or 1, job.state)
            if job.state is not JobState.CREATED:
                raise InvalidJobState("job is not ready to submit")
            if any(not slot.verified for slot in job.assets.values()):
                raise AssetIncomplete("required asset is incomplete")
            if queue_seq is None or queue_seq < 1:
                raise ValueError("queue sequence must be positive")
            job.queue_seq = queue_seq
            job.enqueue_token = secrets.token_urlsafe(24)
            job.state = JobState.QUEUED
            job.updated_at = float(self._clock())
            job.events.publish("state", {"state": JobState.QUEUED.value})
            job.events.publish("queue", {"position": queue_seq})
            return Submission(job.enqueue_token, queue_seq, job.state)

    async def assign_job(
        self,
        job_id: str,
        *,
        enqueue_token: str,
        worker_id: str,
    ) -> RunLease | None:
        job = await self._job_by_id(job_id)
        if job is None:
            return None
        async with job.lock:
            if (
                job.closed
                or job.state is not JobState.QUEUED
                or job.enqueue_token is None
                or not hmac.compare_digest(job.enqueue_token, enqueue_token)
            ):
                return None
            if job.prompt is None:
                return None
            try:
                prompt = job.prompt.decode("utf-8")
            except UnicodeError:
                return None
            params = MappingProxyType(dict(job.params))
            try:
                result_sink = await self._result_store.create_sink(
                    max_bytes=self._max_result_bytes
                )
            except Exception:
                now = float(self._clock())
                job.state = JobState.FAILED
                job.error_code = "RESULT_STORAGE_FAILED"
                job.terminal_purge_at = now + self._terminal_ttl
                job.updated_at = now
                job.events.clear()
                job.events.publish("state", {"state": JobState.FAILED.value})
                job.events.publish("error", {"code": job.error_code})
                try:
                    await self._clean_content(job)
                except ResultStorageError:
                    # The task is already terminal. Retained handles are
                    # retried by ``sweep`` instead of stranding QUEUED/RUNNING.
                    pass
                return None
            job.state = JobState.RUNNING
            job.worker_id = worker_id
            job.run_epoch += 1
            job.cancel_event = asyncio.Event()
            job.result_accumulator = result_sink
            job.progress = {"stage": "inference", "percent": 0}
            job.updated_at = float(self._clock())
            assets: dict[str, bytearray] = {}
            try:
                for asset_id, slot in job.assets.items():
                    assets[job.asset_roles[asset_id]] = slot.consume()
            except Exception:
                for buffer in assets.values():
                    wipe_bytearray(buffer)
                assets.clear()
                await self._result_store.abort(result_sink)
                job.result_accumulator = None
                job.state = JobState.FAILED
                job.error_code = "ASSET_INVALID"
                job.terminal_purge_at = float(self._clock()) + self._terminal_ttl
                job.events.clear()
                job.events.publish("state", {"state": JobState.FAILED.value})
                job.events.publish("error", {"code": job.error_code})
                self._drop_prompt_and_assets(job)
                return None
            self._drop_prompt_and_assets(job)
            job.events.publish("state", {"state": JobState.RUNNING.value})
            job.events.publish("progress", dict(job.progress))
            return RunLease(
                job.run_epoch,
                job.cancel_event,
                job.mode,
                prompt,
                params,
                assets,
            )

    async def update_progress(
        self,
        job_id: str,
        *,
        run_epoch: int,
        stage: str,
        percent: int,
    ) -> JobSnapshot:
        """Publish one sanitised Worker progress update for the active lease."""

        allowed_stages = {"inference", "vae_decode", "encoding"}
        if stage not in allowed_stages:
            raise ValueError("progress stage is invalid")
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 99:
            raise ValueError("progress percent is invalid")
        job = await self._current_run(job_id, run_epoch)
        async with job.lock:
            self._validate_run(job, run_epoch, {JobState.RUNNING, JobState.ENCODING})
            if job.state is JobState.RUNNING and stage == "encoding":
                raise InvalidJobState("encoding progress requires ENCODING state")
            if job.state is JobState.ENCODING and stage != "encoding":
                raise InvalidJobState("inference progress is no longer accepted")
            job.progress = {"stage": stage, "percent": percent}
            job.updated_at = float(self._clock())
            job.events.publish("progress", dict(job.progress))
            return self._snapshot(job, job.updated_at)

    async def mark_encoding(self, job_id: str, *, run_epoch: int) -> JobSnapshot:
        job = await self._current_run(job_id, run_epoch)
        async with job.lock:
            self._validate_run(job, run_epoch, {JobState.RUNNING})
            job.state = JobState.ENCODING
            job.progress = {"stage": "encoding", "percent": 80}
            job.updated_at = float(self._clock())
            job.events.publish("state", {"state": JobState.ENCODING.value})
            job.events.publish("progress", dict(job.progress))
            return self._snapshot(job, job.updated_at)

    async def append_result_chunk(
        self,
        job_id: str,
        *,
        run_epoch: int,
        data: bytes,
    ) -> None:
        job = await self._current_run(job_id, run_epoch)
        async with job.lock:
            self._validate_run(job, run_epoch, {JobState.ENCODING})
            if job.result_accumulator is None:
                raise InvalidJobState("result builder is unavailable")
            try:
                await self._result_store.append(job.result_accumulator, data)
            except (BufferLimitExceeded, ResultStorageError):
                raise
            except Exception:
                raise ResultStorageError("final result storage failed") from None

    async def complete_result(
        self,
        job_id: str,
        *,
        run_epoch: int,
        metadata: dict[str, object] | None = None,
    ) -> JobSnapshot:
        job = await self._current_run(job_id, run_epoch)
        async with job.lock:
            self._validate_run(job, run_epoch, {JobState.ENCODING})
            if job.result_accumulator is None:
                raise InvalidJobState("result builder is unavailable")
            supplied = metadata or {}
            merged_metadata: dict[str, object] = {
                "fps": supplied.get("fps", 24),
                "container": supplied.get("container", "mp4"),
                "video_codec": supplied.get("video_codec", "h264"),
                "width": job.params["width"],
                "height": job.params["height"],
                "audio": job.params["audio"],
                "storage_mode": self._result_store.mode.value,
            }
            try:
                job.result_blob = await self._result_store.seal(
                    job.result_accumulator,
                    metadata=merged_metadata,
                    max_readers=self._max_result_readers,
                )
            except ResultStorageError:
                raise
            except Exception:
                raise ResultStorageError("final result storage failed") from None
            job.result_accumulator = None
            now = float(self._clock())
            job.state = JobState.READY
            job.progress = {"stage": "complete", "percent": 100}
            job.result_ready_at = now
            effective_ttl = min(
                self._result_ttl,
                self._result_ttl_cap
                if self._result_ttl_cap is not None
                else self._result_ttl,
            )
            job.result_deadline = now + effective_ttl
            job.last_access_at = now
            job.worker_id = None
            job.updated_at = now
            job.events.publish("state", {"state": JobState.READY.value})
            job.events.publish("ready", {"expires_in_seconds": int(effective_ttl)})
            return self._snapshot(job, now)

    async def fail_job(
        self,
        job_id: str,
        *,
        run_epoch: int | None = None,
        error_code: str = "GENERATION_FAILED",
    ) -> JobSnapshot | None:
        job = await self._job_by_id(job_id)
        if job is None:
            return None
        async with job.lock:
            if job.closed:
                return None
            if job.state in {JobState.FAILED, JobState.CANCELLED}:
                if run_epoch is not None and job.run_epoch != run_epoch:
                    raise InvalidJobState("run lease is stale")
                if job.cleanup_pending:
                    await self._clean_content(job)
                return self._snapshot(job, float(self._clock()))
            if run_epoch is not None:
                self._validate_run(
                    job,
                    run_epoch,
                    {JobState.RUNNING, JobState.ENCODING},
                )
            now = float(self._clock())
            job.state = JobState.FAILED
            job.error_code = error_code if error_code.isupper() else "GENERATION_FAILED"
            job.terminal_purge_at = now + self._terminal_ttl
            job.updated_at = now
            job.events.clear()
            job.events.publish("state", {"state": JobState.FAILED.value})
            job.events.publish("error", {"code": job.error_code})
            try:
                await self._clean_content(job)
            except ResultStorageError:
                # Storage cleanup is a terminal storage failure even when the
                # original generation failure had another public code.
                job.error_code = "RESULT_STORAGE_FAILED"
                job.events.publish("error", {"code": job.error_code})
                raise
            return self._snapshot(job, now)

    async def fail_result_read(
        self,
        owner_id: str,
        job_id: str,
        *,
        size_bytes: int,
        sha256: str,
    ) -> JobSnapshot | None:
        """Revoke a READY result after its backing reader fails.

        The size/hash pair binds the report to the resource that produced the
        response, so a stale stream cannot fail unrelated state. Any cleanup
        failure retains the store handle for the lifecycle sweeper.
        """

        try:
            job = await self._owned_job(owner_id, job_id)
        except (JobNotFound, JobGone):
            return None
        async with job.lock:
            if (
                job.closed
                or job.state is not JobState.READY
                or job.result_blob is None
                or job.result_blob.size != size_bytes
                or not hmac.compare_digest(job.result_blob.sha256, sha256)
            ):
                return None
            now = float(self._clock())
            job.state = JobState.FAILED
            job.error_code = "RESULT_STORAGE_FAILED"
            job.terminal_purge_at = now + self._terminal_ttl
            job.updated_at = now
            job.events.clear()
            job.events.publish("state", {"state": JobState.FAILED.value})
            job.events.publish("error", {"code": job.error_code})
            await self._clean_content(job)
            return self._snapshot(job, now)

    async def is_run_cancelled(self, job_id: str, *, run_epoch: int) -> bool:
        job = await self._job_by_id(job_id)
        if job is None:
            return True
        async with job.lock:
            return bool(
                job.closed
                or job.run_epoch != run_epoch
                or job.state not in {JobState.RUNNING, JobState.ENCODING}
                or job.cancel_event is None
                or job.cancel_event.is_set()
            )

    async def open_result(self, owner_id: str, job_id: str) -> ResultReader:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            self._require_open(job)
            if job.purge_pending:
                await self._purge_locked(
                    job,
                    reason=job.purge_reason or "lifecycle-retry",
                )
                raise JobGone("job was purged")
            if self._result_expired(job, float(self._clock())):
                await self._purge_locked(job, reason="ttl")
                raise JobGone("job result expired")
            if job.state is not JobState.READY or job.result_blob is None:
                raise InvalidJobState("result is not ready")

            def touch() -> None:
                job.last_access_at = float(self._clock())

            return job.result_blob.open_reader(touch=touch)

    async def ack_result(
        self,
        owner_id: str,
        job_id: str,
        *,
        size_bytes: int,
    ) -> AckOutcome:
        try:
            job = await self._owned_job(owner_id, job_id)
        except JobGone:
            return AckOutcome(job_id, replayed=True)
        async with job.lock:
            if job.closed:
                return AckOutcome(job_id, replayed=True)
            if job.purge_pending:
                await self._purge_locked(
                    job,
                    reason=job.purge_reason or "lifecycle-retry",
                )
                return AckOutcome(job_id, replayed=True)
            if self._result_expired(job, float(self._clock())):
                await self._purge_locked(job, reason="ttl")
                return AckOutcome(job_id, replayed=True)
            if job.state is not JobState.READY or job.result_blob is None:
                raise InvalidJobState("result is not ready")
            if size_bytes != job.result_blob.size:
                raise AckMismatch("acknowledgement does not match")
            await self._purge_locked(job, reason="ack")
            return AckOutcome(job_id)

    async def delete_job(self, owner_id: str, job_id: str) -> DeleteOutcome:
        try:
            job = await self._owned_job(owner_id, job_id)
        except JobGone:
            return DeleteOutcome(job_id, JobState.PURGED, False)
        async with job.lock:
            if job.closed:
                return DeleteOutcome(job_id, JobState.PURGED, False)
            previous = job.state
            if previous is JobState.CANCELLED:
                if job.cleanup_pending:
                    await self._clean_content(job)
                return DeleteOutcome(job_id, previous, True)
            running = previous in {JobState.RUNNING, JobState.ENCODING}
            if running:
                if job.cancel_event is not None:
                    job.cancel_event.set()
                now = float(self._clock())
                job.state = JobState.CANCELLED
                job.terminal_purge_at = now + self._terminal_ttl
                job.updated_at = now
                job.events.clear()
                job.events.publish("state", {"state": JobState.CANCELLED.value})
                await self._clean_content(job)
            else:
                await self._purge_locked(job, reason="delete")
            return DeleteOutcome(job_id, previous, running)

    async def subscribe_events(
        self,
        owner_id: str,
        job_id: str,
        *,
        after_event_id: int = 0,
    ) -> EventSubscription:
        job = await self._owned_job(owner_id, job_id)
        async with job.lock:
            self._require_open(job)
            if job.purge_pending:
                await self._purge_locked(
                    job,
                    reason=job.purge_reason or "lifecycle-retry",
                )
                raise JobGone("job was purged")
            return job.events.subscribe(after_event_id=after_event_id)

    async def purge_job(self, job_id: str, *, reason: str = "lifecycle") -> bool:
        job = await self._job_by_id(job_id)
        if job is None:
            return False
        async with job.lock:
            if job.closed:
                return False
            await self._purge_locked(job, reason=reason)
            return True

    async def tighten_ready_deadlines(self, *, max_remaining_seconds: int) -> int:
        """Only shorten READY deadlines; pressure recovery never extends them."""

        if max_remaining_seconds < 1:
            raise ValueError("pressure result TTL must be positive")
        now = float(self._clock())
        deadline = now + max_remaining_seconds
        async with self._map_lock:
            jobs = tuple(self._jobs.values())
        changed = 0
        for job in jobs:
            async with job.lock:
                if (
                    not job.closed
                    and job.state is JobState.READY
                    and job.result_deadline is not None
                    and deadline < job.result_deadline
                ):
                    job.result_deadline = deadline
                    changed += 1
        return changed

    async def set_result_ttl_cap(self, seconds: int | None) -> None:
        """Configure only future READY deadlines; existing jobs never extend."""

        if seconds is not None and seconds < 1:
            raise ValueError("result TTL cap must be positive")
        self._result_ttl_cap = None if seconds is None else float(seconds)

    async def oldest_ready_job_ids(self, *, limit: int) -> tuple[str, ...]:
        """Return bounded internal candidates ordered by READY time."""

        if limit < 1:
            raise ValueError("ready cleanup limit must be positive")
        async with self._map_lock:
            jobs = tuple(self._jobs.values())
        ready: list[tuple[float, str]] = []
        for job in jobs:
            async with job.lock:
                if (
                    not job.closed
                    and job.state is JobState.READY
                    and job.result_ready_at is not None
                ):
                    ready.append((job.result_ready_at, job.job_id))
        ready.sort()
        return tuple(job_id for _ready_at, job_id in ready[:limit])

    async def non_running_job_ids(self) -> tuple[str, ...]:
        """Return jobs whose content can be reclaimed without interrupting GPUs."""

        async with self._map_lock:
            jobs = tuple(self._jobs.values())
        candidates: list[tuple[float, str]] = []
        for job in jobs:
            async with job.lock:
                if not job.closed and job.state not in {
                    JobState.RUNNING,
                    JobState.ENCODING,
                    JobState.PURGED,
                }:
                    candidates.append((job.created_at, job.job_id))
        candidates.sort()
        return tuple(job_id for _created_at, job_id in candidates)

    async def purge_if_non_running(self, job_id: str, *, reason: str) -> bool:
        """Atomically recheck the pressure candidate before destructive cleanup."""

        job = await self._job_by_id(job_id)
        if job is None:
            return False
        async with job.lock:
            if job.closed or job.state in {JobState.RUNNING, JobState.ENCODING}:
                return False
            await self._purge_locked(job, reason=reason)
            return True

    async def sweep(self, *, now: float | None = None) -> SweepReport:
        current = float(self._clock()) if now is None else float(now)
        async with self._map_lock:
            jobs = tuple(self._jobs.values())
            expired_tombstones = tuple(
                job_id
                for job_id, tombstone in self._tombstones.items()
                if current >= tombstone.expires_at
            )
            for job_id in expired_tombstones:
                self._tombstones.pop(job_id, None)
        result_count = inactive_count = terminal_count = 0
        for job in jobs:
            try:
                async with job.lock:
                    if job.closed:
                        continue
                    if job.purge_pending:
                        pending_reason = job.purge_reason
                        await self._purge_locked(
                            job,
                            reason=pending_reason or "lifecycle-retry",
                        )
                        if pending_reason == "ttl":
                            result_count += 1
                        elif pending_reason == "terminal-ttl":
                            terminal_count += 1
                        elif pending_reason == "inactive-ttl":
                            inactive_count += 1
                        continue
                    if (
                        job.state in {JobState.FAILED, JobState.CANCELLED}
                        and job.cleanup_pending
                    ):
                        await self._clean_content(job)
                    if (
                        job.state is JobState.READY
                        and job.result_deadline is not None
                        and current >= job.result_deadline
                    ):
                        await self._purge_locked(job, reason="ttl")
                        result_count += 1
                    elif (
                        job.state in {JobState.FAILED, JobState.CANCELLED}
                        and job.terminal_purge_at is not None
                        and current >= job.terminal_purge_at
                    ):
                        await self._purge_locked(job, reason="terminal-ttl")
                        terminal_count += 1
                    elif (
                        job.state in {JobState.CREATED, JobState.UPLOADING}
                        and current - job.updated_at >= self._inactive_ttl
                    ):
                        await self._purge_locked(job, reason="inactive-ttl")
                        inactive_count += 1
            except ResultStorageError:
                # One broken file must not block expiry/cleanup for every
                # other job. The retained handle is retried next sweep.
                continue
        return SweepReport(
            results_expired=result_count,
            inactive_jobs_purged=inactive_count,
            terminal_jobs_purged=terminal_count,
            tombstones_removed=len(expired_tombstones),
        )

    async def shutdown(self) -> None:
        self._closed = True
        async with self._map_lock:
            jobs = tuple(self._jobs.values())
        for job in jobs:
            async with job.lock:
                if not job.closed:
                    if job.cancel_event is not None:
                        job.cancel_event.set()
                    await self._purge_locked(job, reason="shutdown")
        async with self._map_lock:
            self._jobs.clear()
            self._tombstones.clear()
            self._idempotency.clear()

    async def _owned_job(self, owner_id: str, job_id: str) -> _Job:
        now = float(self._clock())
        async with self._map_lock:
            job = self._jobs.get(job_id)
            if job is not None and hmac.compare_digest(job.owner_id, owner_id):
                return job
            tombstone = self._tombstones.get(job_id)
            if tombstone is not None and now >= tombstone.expires_at:
                self._tombstones.pop(job_id, None)
                tombstone = None
            if tombstone is not None and hmac.compare_digest(tombstone.owner_id, owner_id):
                raise JobGone("job was purged")
        raise JobNotFound("job was not found")

    async def _job_by_id(self, job_id: str) -> _Job | None:
        async with self._map_lock:
            return self._jobs.get(job_id)

    async def _current_run(self, job_id: str, run_epoch: int) -> _Job:
        job = await self._job_by_id(job_id)
        if job is None:
            raise JobNotFound("run does not exist")
        return job

    def _validate_run(
        self,
        job: _Job,
        run_epoch: int,
        allowed_states: set[JobState],
        *,
        allow_cancelled: bool = False,
    ) -> None:
        if job.closed or job.run_epoch != run_epoch or job.state not in allowed_states:
            if allow_cancelled and job.state is JobState.CANCELLED:
                return
            raise InvalidJobState("run lease is stale")
        if job.cancel_event is None or job.cancel_event.is_set():
            raise InvalidJobState("run was cancelled")

    def _require_open(self, job: _Job) -> None:
        if job.closed:
            raise JobGone("job was purged")

    def _snapshot(self, job: _Job, now: float) -> JobSnapshot:
        assets = tuple(
            AssetView(
                asset_id=asset_id,
                role=job.asset_roles[asset_id],
                state=snapshot.state,
                size=snapshot.size,
            )
            for asset_id, slot in job.assets.items()
            for snapshot in (slot.snapshot(),)
        )
        result = None
        expires = None
        if job.state is JobState.READY and job.result_blob is not None:
            result = ResultView(
                size=job.result_blob.size,
                sha256=job.result_blob.sha256,
                metadata=job.result_blob.metadata,
            )
            expires = max(0, int((job.result_deadline or now) - now))
        return JobSnapshot(
            job_id=job.job_id,
            owner_id=job.owner_id,
            state=job.state,
            mode=job.mode,
            params=job.params,
            assets=assets,
            queue_seq=job.queue_seq,
            progress=None if job.progress is None else MappingProxyType(dict(job.progress)),
            error_code=job.error_code,
            result=result,
            expires_in_seconds=expires,
        )

    def _drop_prompt_and_assets(self, job: _Job) -> None:
        wipe_bytearray(job.prompt)
        job.prompt = None
        buffers: list[bytearray] = []
        for slot in job.assets.values():
            buffers.extend(slot.drain())
        wipe_buffers(buffers)

    async def _clean_content(self, job: _Job) -> None:
        if job.cancel_event is not None:
            job.cancel_event.set()
        self._drop_prompt_and_assets(job)
        job.params = MappingProxyType({"mode": job.mode})
        cleanup_failed = False
        if job.result_accumulator is not None:
            try:
                await self._result_store.abort(job.result_accumulator)
            except Exception:
                cleanup_failed = True
            else:
                job.result_accumulator = None
        if job.result_blob is not None:
            try:
                await self._result_store.destroy(job.result_blob)
            except Exception:
                cleanup_failed = True
            else:
                job.result_blob = None
        job.cleanup_pending = bool(
            job.result_accumulator is not None or job.result_blob is not None
        )
        if not job.cleanup_pending:
            job.result_ready_at = None
            job.result_deadline = None
            job.last_access_at = None
        job.worker_id = None
        job.enqueue_token = None
        job.queue_seq = None
        job.progress = None
        if cleanup_failed:
            raise ResultStorageError("final result storage failed") from None

    @staticmethod
    def _result_expired(job: _Job, now: float) -> bool:
        return bool(
            job.state is JobState.READY
            and job.result_deadline is not None
            and now >= job.result_deadline
        )

    async def _purge_locked(self, job: _Job, *, reason: str) -> None:
        if not job.purge_pending:
            job.purge_pending = True
            job.purge_reason = reason
        await self._clean_content(job)
        job.state = JobState.PURGED
        job.error_code = None
        job.progress = None
        job.terminal_purge_at = None
        job.cleanup_pending = False
        job.purge_pending = False
        job.purge_reason = None
        job.closed = True
        try:
            job.events.publish("purged", {"state": JobState.PURGED.value})
        except ResourceClosed:
            pass
        job.events.close()
        now = float(self._clock())
        async with self._map_lock:
            if self._jobs.get(job.job_id) is job:
                self._jobs.pop(job.job_id, None)
            self._tombstones[job.job_id] = _Tombstone(
                owner_id=job.owner_id,
                expires_at=now + self._tombstone_ttl,
            )
            if job.idempotency_key is not None:
                self._idempotency.pop((job.owner_id, job.idempotency_key), None)


__all__ = [
    "AckMismatch",
    "AckOutcome",
    "AssetAlreadyVerified",
    "AssetIncomplete",
    "AssetNotFound",
    "AssetView",
    "CreateOutcome",
    "DeleteOutcome",
    "IdempotencyConflict",
    "InvalidJobState",
    "JobGone",
    "JobNotFound",
    "JobRegistry",
    "JobSnapshot",
    "JobState",
    "ResultView",
    "RunLease",
    "Submission",
    "SweepReport",
]
