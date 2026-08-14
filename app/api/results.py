"""Revocable final-result download and acknowledgement routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from starlette.responses import JSONResponse, StreamingResponse

from app.api.dependencies import authenticated
from app.api.jobs import _owned_snapshot, _read_bounded_json
from app.core.auth import AuthContext
from app.core.errors import APIError, ErrorCode
from app.core.job_registry import AckMismatch, InvalidJobState, JobGone, JobNotFound
from app.core.memory_store import ReaderCancelled, ReaderLimitExceeded, ResourceClosed
from app.core.result_store import ResultStorageError
from app.core.schemas import AckRequest, AckResponse


router = APIRouter(prefix="/v1/jobs", tags=["results"])


@router.get("/{job_id}/result")
async def download_result(
    request: Request,
    job_id: str,
    context: AuthContext = Depends(authenticated),
) -> StreamingResponse:
    snapshot = await _owned_snapshot(request, context, job_id)
    if snapshot.result is None:
        raise APIError(ErrorCode.JOB_NOT_READY)
    try:
        reader = await request.app.state.registry.open_result(context.owner_id, job_id)
    except InvalidJobState:
        raise APIError(ErrorCode.JOB_NOT_READY) from None
    except (JobNotFound, JobGone):
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    except ReaderLimitExceeded:
        raise APIError(
            ErrorCode.RATE_LIMITED,
            headers={"Retry-After": "1"},
        ) from None
    except (ResultStorageError, ResourceClosed):
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None

    async def stream():
        try:
            async for chunk in reader.iter_chunks():
                if not request.app.state.credential_store.is_active(context):
                    reader.close()
                    return
                yield chunk
        except ResultStorageError:
            # Headers may already be committed, so the current response can
            # only terminate. Revoke the authoritative READY state to prevent
            # later clients from observing or acknowledging a fake result.
            try:
                await request.app.state.registry.fail_result_read(
                    context.owner_id,
                    job_id,
                    size_bytes=reader.size,
                    sha256=reader.sha256,
                )
            except ResultStorageError:
                # The registry terminalizes before cleanup and retains the
                # resource for its lifecycle sweeper.
                pass
            return
        except (ReaderCancelled, ResourceClosed):
            return
        finally:
            reader.close()

    return StreamingResponse(
        stream(),
        media_type="video/mp4",
        headers={
            "Content-Length": str(reader.size),
            "X-Content-SHA256": reader.sha256,
            "Cache-Control": "no-store",
            "Accept-Ranges": "none",
        },
    )


@router.post("/{job_id}/ack", response_model=AckResponse)
async def acknowledge_result(
    request: Request,
    job_id: str,
    context: AuthContext = Depends(authenticated),
) -> JSONResponse:
    # Ownership is established before the body is read or validated.
    try:
        await request.app.state.registry.get_owned(context.owner_id, job_id)
    except JobGone:
        return JSONResponse(
            AckResponse(job_id=job_id).model_dump(),
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )
    except JobNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None
    content_types = request.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != (
        "application/json"
    ):
        raise APIError(ErrorCode.UNSUPPORTED_MEDIA)
    raw = await _read_bounded_json(request, max_bytes=2048)
    try:
        body = AckRequest.model_validate_json(raw)
    except ValidationError:
        raise APIError(ErrorCode.INVALID_ARGUMENT) from None
    try:
        await request.app.state.registry.ack_result(
            context.owner_id,
            job_id,
            size_bytes=body.size_bytes,
        )
    except AckMismatch:
        raise APIError(ErrorCode.ACK_MISMATCH) from None
    except InvalidJobState:
        raise APIError(ErrorCode.JOB_NOT_READY) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None
    return JSONResponse(
        AckResponse(job_id=job_id).model_dump(),
        status_code=200,
        headers={"Cache-Control": "no-store"},
    )


__all__ = ["router"]
