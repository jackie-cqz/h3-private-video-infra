"""Authenticated, replayable, byte-bounded server-sent events."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request
from starlette.responses import StreamingResponse

from app.api.dependencies import authenticated
from app.core.auth import AuthContext
from app.core.errors import APIError, ErrorCode
from app.core.job_registry import JobGone, JobNotFound
from app.core.memory_store import ResourceClosed
from app.core.result_store import ResultStorageError


router = APIRouter(prefix="/v1/jobs", tags=["events"])
HEARTBEAT_SECONDS = 15.0


@router.get("/{job_id}/events")
async def job_events(
    request: Request,
    job_id: str,
    context: AuthContext = Depends(authenticated),
) -> StreamingResponse:
    # Parse replay input only after ownership is established.
    try:
        await request.app.state.registry.get_owned(context.owner_id, job_id)
    except JobNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except JobGone:
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None
    last_event_ids = request.headers.getlist("last-event-id")
    if len(last_event_ids) > 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    raw_last_id = last_event_ids[0] if last_event_ids else "0"
    try:
        last_event_id = int(raw_last_id, 10)
    except ValueError:
        raise APIError(ErrorCode.INVALID_ARGUMENT) from None
    if last_event_id < 0:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    try:
        subscription = await request.app.state.registry.subscribe_events(
            context.owner_id,
            job_id,
            after_event_id=last_event_id,
        )
    except (JobNotFound, JobGone):
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    except ResultStorageError:
        raise APIError(ErrorCode.RESULT_STORAGE_FAILED) from None

    async def stream():
        try:
            while not await request.is_disconnected():
                if not request.app.state.credential_store.is_active(context):
                    return
                batch = await subscription.next_batch(timeout=HEARTBEAT_SECONDS)
                if not request.app.state.credential_store.is_active(context):
                    return
                if batch.reset_required:
                    yield b"event: state\ndata: {\"resync\":true}\n\n"
                for event in batch.events:
                    yield event.sse_bytes
                if batch.timed_out:
                    yield b"event: heartbeat\ndata: {}\n\n"
                if batch.closed:
                    return
                await asyncio.sleep(0)
        except ResourceClosed:
            return
        finally:
            subscription.close()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


__all__ = ["router"]
