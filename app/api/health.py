"""Content-safe health and capability endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response

from app.api.dependencies import authenticated
from app.core.auth import AuthContext
from app.core.scheduler import WorkerState
from app.core.memory_pressure import MemoryPressureLevel
from app.core.schemas import (
    ALLOWED_DURATIONS_SECONDS,
    ALLOWED_RESOLUTIONS,
    CapabilityLimits,
    CapabilitiesResponse,
    HealthResponse,
    ResolutionCapability,
    WorkerCounts,
)


router = APIRouter(prefix="/v1", tags=["service"])


@router.get("/health", response_model=HealthResponse)
async def health(request: Request, response: Response) -> HealthResponse:
    """Return aggregate process/Mock Worker health without topology details."""

    snapshot = await request.app.state.scheduler.snapshot()
    healthy_states = {WorkerState.IDLE, WorkerState.BUSY}
    healthy = sum(worker.state in healthy_states for worker in snapshot.workers)
    busy = sum(worker.state is WorkerState.BUSY for worker in snapshot.workers)
    runtime = request.app.state.settings
    pressure_level = request.app.state.memory_pressure.level
    if request.app.state.draining or (
        not snapshot.accepting
        and pressure_level is MemoryPressureLevel.NORMAL
    ):
        status = "draining"
    elif (
        healthy == len(snapshot.workers)
        and pressure_level is MemoryPressureLevel.NORMAL
    ):
        status = "ok"
    else:
        status = "degraded"
    response.headers["Cache-Control"] = "no-store"
    return HealthResponse(
        status=status,
        version=runtime.version,
        workers=WorkerCounts(total=len(snapshot.workers), healthy=healthy, busy=busy),
        memory_pressure=pressure_level.value,
    )


@router.get("/capabilities", response_model=CapabilitiesResponse)
async def capabilities(
    request: Request,
    response: Response,
    _context: AuthContext = Depends(authenticated),
) -> CapabilitiesResponse:
    del _context
    settings = request.app.state.settings
    response.headers["Cache-Control"] = "no-store"
    modes = list(getattr(request.app.state, "supported_modes", ("t2v",)))
    return CapabilitiesResponse(
        modes=modes,
        resolutions=[
            ResolutionCapability(width=width, height=height)
            for width, height in sorted(ALLOWED_RESOLUTIONS)
        ],
        durations_seconds=sorted(ALLOWED_DURATIONS_SECONDS),
        audio_supported=True,
        ready_ttl_seconds=settings.result_ttl_seconds,
        server_version=settings.version,
        limits=CapabilityLimits(
            max_prompt_utf8_bytes=settings.max_prompt_utf8_bytes,
            max_asset_bytes=settings.max_asset_bytes,
            max_result_bytes=settings.max_result_bytes,
            max_queue_size=settings.max_queue_size,
            max_owner_submitted_jobs=settings.max_owner_submitted_jobs,
            max_token_running_jobs=settings.max_token_running_jobs,
            max_result_readers=settings.max_result_readers,
        ),
        result_storage_mode=settings.result_storage_mode.value,
    )


__all__ = ["router"]
