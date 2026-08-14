"""Creation, submission, query and deletion routes."""

from __future__ import annotations

import asyncio
import hashlib

from fastapi import APIRouter, Depends, Request, Response
from pydantic import ValidationError

from app.api.dependencies import authenticated
from app.core.auth import AuthContext
from app.core.errors import APIError, ErrorCode
from app.core.job_registry import (
    AssetIncomplete,
    IdempotencyConflict,
    InvalidJobState,
    JobGone,
    JobNotFound,
    JobSnapshot,
    JobState,
)
from app.core.scheduler import (
    OwnerSubmissionLimitError,
    QueueFullError,
    SchedulerDrainingError,
)
from app.core.schemas import (
    AssetSlotResponse,
    AudioResultInfo,
    CreateJobRequest,
    CreateJobResponse,
    JobResponse,
    ResultInfo,
    SanitizedJobError,
    SubmitJobResponse,
)
from app.core.result_store import ResultStorageError


router = APIRouter(prefix="/v1/jobs", tags=["jobs"])
MAX_CREATE_BODY_BYTES = 64 * 1024


async def _owned_snapshot(request: Request, context: AuthContext, job_id: str) -> JobSnapshot:
    try:
        return await request.app.state.registry.get_owned(context.owner_id, job_id)
    except JobNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except JobGone:
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None


async def _read_bounded_json(request: Request, *, max_bytes: int) -> bytes:
    content_lengths = request.headers.getlist("content-length")
    if len(content_lengths) > 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    content_length = content_lengths[0] if content_lengths else None
    if content_length is not None:
        try:
            declared = int(content_length, 10)
        except ValueError:
            raise APIError(ErrorCode.INVALID_ARGUMENT) from None
        if declared < 0 or declared > max_bytes:
            raise APIError(ErrorCode.INVALID_ARGUMENT)
    buffer = bytearray()
    try:
        async for chunk in request.stream():
            if len(buffer) + len(chunk) > max_bytes:
                raise APIError(ErrorCode.INVALID_ARGUMENT)
            buffer.extend(chunk)
        return bytes(buffer)
    finally:
        for index in range(len(buffer)):
            buffer[index] = 0


def _job_response(snapshot: JobSnapshot, *, queue_position: int | None = None) -> JobResponse:
    result = None
    if snapshot.result is not None:
        metadata = snapshot.result.metadata
        audio_present = bool(metadata.get("audio", False))
        result = ResultInfo(
            size_bytes=snapshot.result.size,
            sha256=snapshot.result.sha256,
            width=int(metadata["width"]),
            height=int(metadata["height"]),
            storage_mode=str(metadata["storage_mode"]),
            audio=AudioResultInfo(
                present=audio_present,
                codec="aac-lc" if audio_present else None,
                sample_rate_hz=32000 if audio_present else None,
                channels=2 if audio_present else None,
            ),
        )
    error = (
        SanitizedJobError(code=snapshot.error_code)
        if snapshot.state is JobState.FAILED and snapshot.error_code
        else None
    )
    return JobResponse(
        job_id=snapshot.job_id,
        state=snapshot.state.value,
        mode=snapshot.mode,
        queue_position=queue_position if snapshot.state is JobState.QUEUED else None,
        progress=dict(snapshot.progress) if snapshot.progress is not None else None,
        expires_in_seconds=snapshot.expires_in_seconds,
        result=result,
        error=error,
    )


@router.post("", response_model=CreateJobResponse)
async def create_job(
    request: Request,
    response: Response,
    context: AuthContext = Depends(authenticated),
) -> CreateJobResponse:
    if (
        request.app.state.draining
        or not request.app.state.memory_pressure.allows_new_jobs()
    ):
        raise APIError(ErrorCode.SERVICE_DRAINING)
    content_types = request.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != (
        "application/json"
    ):
        raise APIError(ErrorCode.UNSUPPORTED_MEDIA)
    raw = await _read_bounded_json(request, max_bytes=MAX_CREATE_BODY_BYTES)
    try:
        body = CreateJobRequest.model_validate_json(raw)
    except ValidationError:
        raise APIError(ErrorCode.INVALID_ARGUMENT) from None
    idempotency_keys = request.headers.getlist("idempotency-key")
    if len(idempotency_keys) != 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    idempotency_key = idempotency_keys[0]
    if (
        not 1 <= len(idempotency_key) <= 128
        or any(character.isspace() for character in idempotency_key)
    ):
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    fingerprint = hashlib.sha256(raw).digest()
    params = body.model_dump(exclude={"mode", "prompt"})
    try:
        outcome = await request.app.state.registry.create_job(
            context.owner_id,
            mode=body.mode,
            prompt=body.prompt,
            params=params,
            asset_limits={"input_image": request.app.state.settings.max_asset_bytes}
            if body.mode == "i2v"
            else {},
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
    except IdempotencyConflict:
        raise APIError(ErrorCode.IDEMPOTENCY_CONFLICT) from None
    except Exception as exc:
        if exc.__class__.__name__ == "ResourceClosed":
            raise APIError(ErrorCode.SERVICE_DRAINING) from None
        raise
    response.status_code = 200 if outcome.replayed else 201
    response.headers["Cache-Control"] = "no-store"
    if outcome.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return CreateJobResponse(
        job_id=outcome.job.job_id,
        assets=[
            AssetSlotResponse(
                asset_id=asset.asset_id,
                role="input_image",
                state="VERIFIED" if asset.state.value == "VERIFIED" else "EMPTY",
                max_size_bytes=request.app.state.settings.max_asset_bytes,
            )
            for asset in outcome.job.assets
        ],
    )


@router.post("/{job_id}/submit", response_model=SubmitJobResponse)
async def submit_job(
    request: Request,
    job_id: str,
    response: Response,
    context: AuthContext = Depends(authenticated),
) -> SubmitJobResponse:
    snapshot = await _owned_snapshot(request, context, job_id)
    transfer_encodings = request.headers.getlist("transfer-encoding")
    if transfer_encodings:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    content_lengths = request.headers.getlist("content-length")
    if len(content_lengths) > 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    if content_lengths:
        try:
            submit_body_length = int(content_lengths[0], 10)
        except ValueError:
            raise APIError(ErrorCode.INVALID_ARGUMENT) from None
        if submit_body_length != 0:
            raise APIError(ErrorCode.INVALID_ARGUMENT)
    if snapshot.state is JobState.UPLOADING:
        raise APIError(ErrorCode.INVALID_STATE)
    if snapshot.state is not JobState.CREATED:
        position = await request.app.state.scheduler.queue_position(job_id)
        response.headers["Cache-Control"] = "no-store"
        return SubmitJobResponse(
            job_id=job_id,
            state=snapshot.state.value,
            queue_position=position,
        )
    try:
        receipt = await request.app.state.scheduler.submit(
            job_id=job_id,
            owner_id=context.owner_id,
            token_id=context.kid,
        )
    except QueueFullError:
        raise APIError(ErrorCode.QUEUE_FULL, headers={"Retry-After": "1"}) from None
    except OwnerSubmissionLimitError:
        raise APIError(ErrorCode.RATE_LIMITED, headers={"Retry-After": "1"}) from None
    except SchedulerDrainingError:
        raise APIError(ErrorCode.SERVICE_DRAINING) from None
    except AssetIncomplete:
        raise APIError(ErrorCode.ASSET_INCOMPLETE) from None
    except InvalidJobState:
        # A concurrent replay can observe CREATED immediately before the first
        # submit finishes all the way through READY.  Re-read the authoritative
        # state instead of turning an idempotent replay into a spurious 409.
        current = await _owned_snapshot(request, context, job_id)
        if current.state in {
            JobState.QUEUED,
            JobState.RUNNING,
            JobState.ENCODING,
            JobState.READY,
            JobState.FAILED,
            JobState.CANCELLED,
        }:
            position = await request.app.state.scheduler.queue_position(job_id)
            response.status_code = 200
            response.headers["Cache-Control"] = "no-store"
            return SubmitJobResponse(
                job_id=job_id,
                state=current.state.value,
                queue_position=position,
            )
        raise APIError(ErrorCode.INVALID_STATE) from None
    except (JobGone, JobNotFound):
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    response.status_code = 200 if receipt.replayed else 202
    response.headers["Cache-Control"] = "no-store"
    return SubmitJobResponse(
        job_id=job_id,
        state="QUEUED",
        queue_position=receipt.queue_position or None,
    )


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(
    request: Request,
    job_id: str,
    response: Response,
    context: AuthContext = Depends(authenticated),
) -> JobResponse:
    snapshot = await _owned_snapshot(request, context, job_id)
    position = (
        await request.app.state.scheduler.queue_position(job_id)
        if snapshot.state is JobState.QUEUED
        else None
    )
    if snapshot.state is JobState.QUEUED and position is None:
        # The scheduler has atomically claimed this FIFO item and is about to
        # publish RUNNING in the registry.  Avoid constructing an impossible
        # QUEUED response during that event-loop boundary.
        await asyncio.sleep(0)
        snapshot = await _owned_snapshot(request, context, job_id)
        position = (
            await request.app.state.scheduler.queue_position(job_id)
            if snapshot.state is JobState.QUEUED
            else None
        )
        if snapshot.state is JobState.QUEUED and position is None:
            position = 1
    response.headers["Cache-Control"] = "no-store"
    return _job_response(snapshot, queue_position=position)


@router.delete("/{job_id}", status_code=204)
async def delete_job(
    request: Request,
    job_id: str,
    context: AuthContext = Depends(authenticated),
) -> Response:
    # Establish ownership before changing scheduler state.  Unknown and
    # cross-owner identifiers are intentionally indistinguishable.
    try:
        await request.app.state.registry.get_owned(context.owner_id, job_id)
    except JobGone:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    except JobNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None
    storage_failure = False
    try:
        await request.app.state.registry.delete_job(context.owner_id, job_id)
    except ResultStorageError:
        # RUNNING/ENCODING is already terminalized before cleanup starts. The
        # scheduler must still release its queue/run bookkeeping on a failed
        # unlink, while the registry retains the handle for sweep retry.
        storage_failure = True
    finally:
        await request.app.state.scheduler.cancel(job_id)
    if storage_failure:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


__all__ = ["_owned_snapshot", "_read_bounded_json", "router"]
