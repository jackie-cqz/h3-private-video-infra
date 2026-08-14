"""Raw, bounded, in-memory asset upload route."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request

from app.api.dependencies import authenticated
from app.api.jobs import _owned_snapshot
from app.core.auth import AuthContext
from app.core.errors import APIError, ErrorCode
from app.core.job_registry import (
    AssetAlreadyVerified,
    AssetNotFound,
    InvalidJobState,
    JobGone,
    JobNotFound,
)
from app.core.memory_store import (
    BufferLimitExceeded,
    IntegrityMismatch,
    ResourceClosed,
    StaleLease,
)
from app.core.schemas import UploadAssetResponse


router = APIRouter(prefix="/v1/jobs", tags=["assets"])
SHA256_PATTERN = re.compile(r"^[0-9A-Fa-f]{64}$")


@router.put("/{job_id}/assets/{asset_id}", response_model=UploadAssetResponse)
async def upload_asset(
    request: Request,
    job_id: str,
    asset_id: str,
    context: AuthContext = Depends(authenticated),
) -> UploadAssetResponse:
    # Object authorization deliberately precedes header validation.
    await _owned_snapshot(request, context, job_id)
    if request.app.state.draining:
        raise APIError(ErrorCode.SERVICE_DRAINING)
    content_types = request.headers.getlist("content-type")
    if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != (
        "application/octet-stream"
    ):
        raise APIError(ErrorCode.UNSUPPORTED_MEDIA)
    content_lengths = request.headers.getlist("content-length")
    if not content_lengths:
        raise APIError(ErrorCode.CONTENT_LENGTH_REQUIRED)
    if len(content_lengths) != 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    raw_length = content_lengths[0]
    try:
        content_length = int(raw_length, 10)
    except ValueError:
        raise APIError(ErrorCode.INVALID_ARGUMENT) from None
    if content_length <= 0:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    if content_length > request.app.state.settings.max_asset_bytes:
        raise APIError(ErrorCode.ASSET_TOO_LARGE)
    if not request.app.state.memory_pressure.allows_asset_upload(content_length):
        if request.app.state.memory_pressure.allows_new_jobs():
            raise APIError(ErrorCode.ASSET_TOO_LARGE)
        raise APIError(ErrorCode.SERVICE_DRAINING)
    expected_values = request.headers.getlist("x-content-sha256")
    if len(expected_values) != 1:
        raise APIError(ErrorCode.INVALID_ARGUMENT)
    expected = expected_values[0]
    if SHA256_PATTERN.fullmatch(expected) is None:
        raise APIError(ErrorCode.INVALID_ARGUMENT)

    upload = None
    committed = False
    try:
        upload = await request.app.state.registry.begin_asset_upload(
            context.owner_id,
            job_id,
            asset_id,
            content_length=content_length,
            expected_sha256=expected,
        )
        async for chunk in request.stream():
            upload.append(chunk)
        upload.finish()
        view = await request.app.state.registry.commit_asset_upload(
            context.owner_id,
            job_id,
            asset_id,
            upload,
        )
        committed = True
        return UploadAssetResponse(
            asset_id=asset_id,
            size_bytes=view.size,
        )
    except AssetAlreadyVerified:
        raise APIError(ErrorCode.ASSET_ALREADY_VERIFIED) from None
    except AssetNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except BufferLimitExceeded:
        raise APIError(ErrorCode.ASSET_TOO_LARGE) from None
    except IntegrityMismatch:
        raise APIError(ErrorCode.ASSET_HASH_MISMATCH) from None
    except InvalidJobState:
        raise APIError(ErrorCode.INVALID_STATE) from None
    except JobNotFound:
        raise APIError(ErrorCode.JOB_NOT_FOUND) from None
    except JobGone:
        raise APIError(ErrorCode.JOB_EXPIRED) from None
    except (ResourceClosed, StaleLease):
        raise APIError(ErrorCode.INVALID_STATE) from None
    finally:
        if upload is not None and not committed:
            await request.app.state.registry.abort_asset_upload(
                context.owner_id,
                job_id,
                asset_id,
                upload,
            )


__all__ = ["router"]
