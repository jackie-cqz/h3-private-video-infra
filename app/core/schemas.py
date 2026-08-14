"""Strict, content-safe schemas for the public v1 API.

This module deliberately contains no logging and does not include user input in
validation messages.  The HTTP layer is responsible for translating Pydantic
validation failures to the service's stable ``INVALID_ARGUMENT`` response.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)


MAX_PROMPT_UTF8_BYTES = 32 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_RESULT_BYTES = 512 * 1024 * 1024
MAX_QUEUE_SIZE = 16
RESULT_TTL_SECONDS = 600

ALLOWED_RESOLUTIONS = frozenset(
    {
        (768, 768),
    }
)
ALLOWED_DURATIONS_SECONDS = frozenset({5, 10, 15})

JobMode = Literal["t2v", "i2v"]
JobState = Literal[
    "CREATED",
    "UPLOADING",
    "QUEUED",
    "RUNNING",
    "ENCODING",
    "READY",
    "FAILED",
    "CANCELLED",
    "PURGED",
]

BoundedSteps = Annotated[StrictInt, Field(ge=1, le=100)]
BoundedSeed = Annotated[StrictInt, Field(ge=0, le=(2**63) - 1)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
PositiveInt = Annotated[StrictInt, Field(gt=0)]


class StrictSchema(BaseModel):
    """Base model used by all wire schemas.

    ``strict=True`` prevents JSON strings, floats, and booleans from being
    silently coerced into numeric API fields.  Unknown fields are rejected so
    workflow, path, model, and similar controls cannot be smuggled through a
    permissive request model.
    """

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        str_strip_whitespace=False,
        validate_default=True,
    )


class CreateJobRequest(StrictSchema):
    """Validated body for ``POST /v1/jobs``.

    Prompt validation is byte based, as required by the PRD.  The original
    string is returned unchanged: whitespace is not stripped and Unicode is
    not normalized.
    """

    mode: JobMode
    prompt: StrictStr
    width: StrictInt
    height: StrictInt
    duration_seconds: StrictInt
    steps: BoundedSteps
    seed: BoundedSeed
    audio: StrictBool

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("prompt contains a prohibited character")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("prompt must be valid UTF-8") from exc
        if size == 0 or size > MAX_PROMPT_UTF8_BYTES:
            raise ValueError("prompt UTF-8 length is outside the allowed range")
        return value

    @model_validator(mode="after")
    def validate_capability_tuple(self) -> CreateJobRequest:
        if (self.width, self.height) not in ALLOWED_RESOLUTIONS:
            raise ValueError("resolution is not supported")
        if self.duration_seconds not in ALLOWED_DURATIONS_SECONDS:
            raise ValueError("duration is not supported")
        return self


class AckRequest(StrictSchema):
    """Validated body for ``POST /v1/jobs/{job_id}/ack``.

    The public acknowledgement contract confirms the received byte count. A
    well-formed but nonmatching size remains a valid instance; the job service
    reports that case as HTTP 409 ``ACK_MISMATCH``. Result SHA-256 remains a
    download-integrity header and READY metadata field, not ACK input.
    """

    size_bytes: NonNegativeInt


class AssetSlotResponse(StrictSchema):
    asset_id: StrictStr
    role: Literal["input_image"]
    state: Literal["EMPTY", "VERIFIED"]
    max_size_bytes: PositiveInt = MAX_IMAGE_BYTES


class CreateJobResponse(StrictSchema):
    job_id: StrictStr
    state: Literal["CREATED"] = "CREATED"
    assets: list[AssetSlotResponse] = Field(default_factory=list)


class UploadAssetResponse(StrictSchema):
    asset_id: StrictStr
    state: Literal["VERIFIED"] = "VERIFIED"
    size_bytes: PositiveInt
    job_state: Literal["CREATED"] = "CREATED"


class WorkerCounts(StrictSchema):
    total: NonNegativeInt
    healthy: NonNegativeInt
    busy: NonNegativeInt


class HealthResponse(StrictSchema):
    status: Literal["ok", "draining", "degraded"]
    version: StrictStr
    workers: WorkerCounts
    memory_pressure: Literal["NORMAL", "PRESSURE", "CRITICAL", "EMERGENCY"]


class ResolutionCapability(StrictSchema):
    width: PositiveInt
    height: PositiveInt


class CapabilityLimits(StrictSchema):
    max_prompt_utf8_bytes: PositiveInt
    max_asset_bytes: PositiveInt
    max_result_bytes: PositiveInt
    max_queue_size: PositiveInt
    max_owner_submitted_jobs: PositiveInt
    max_token_running_jobs: PositiveInt
    max_result_readers: PositiveInt


class CapabilitiesResponse(StrictSchema):
    modes: list[JobMode]
    resolutions: list[ResolutionCapability]
    durations_seconds: list[PositiveInt]
    audio_supported: StrictBool
    ready_ttl_seconds: PositiveInt
    server_version: StrictStr
    limits: CapabilityLimits
    result_storage_mode: Literal["memory", "persistent"]
    api_version: Literal["v1"] = "v1"


class SubmitJobResponse(StrictSchema):
    job_id: StrictStr
    state: JobState
    queue_position: PositiveInt | None = None


class AudioResultInfo(StrictSchema):
    present: StrictBool
    codec: Literal["aac-lc"] | None = None
    sample_rate_hz: Literal[32000] | None = None
    channels: Literal[2] | None = None

    @model_validator(mode="after")
    def validate_audio_metadata(self) -> AudioResultInfo:
        metadata = (self.codec, self.sample_rate_hz, self.channels)
        if self.present and any(value is None for value in metadata):
            raise ValueError("audio metadata is required when audio is present")
        if not self.present and any(value is not None for value in metadata):
            raise ValueError("audio metadata must be absent when audio is not present")
        return self


class ResultInfo(StrictSchema):
    size_bytes: PositiveInt
    sha256: StrictStr
    width: StrictInt
    height: StrictInt
    fps: Literal[24] = 24
    container: Literal["mp4"] = "mp4"
    video_codec: Literal["h264"] = "h264"
    storage_mode: Literal["memory", "persistent"]
    audio: AudioResultInfo

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("sha256 must be lowercase hexadecimal")
        return value

    @model_validator(mode="after")
    def validate_result_capabilities(self) -> ResultInfo:
        if self.size_bytes > MAX_RESULT_BYTES:
            raise ValueError("result size exceeds the configured limit")
        if (self.width, self.height) not in ALLOWED_RESOLUTIONS:
            raise ValueError("resolution is not supported")
        return self


class SanitizedJobError(StrictSchema):
    code: StrictStr


class JobResponse(StrictSchema):
    job_id: StrictStr
    state: JobState
    mode: JobMode
    queue_position: PositiveInt | None = None
    progress: dict[StrictStr, StrictInt | StrictStr] | None = None
    expires_in_seconds: NonNegativeInt | None = None
    result: ResultInfo | None = None
    error: SanitizedJobError | None = None

    @model_validator(mode="after")
    def validate_state_specific_fields(self) -> JobResponse:
        if self.state == "READY":
            if self.result is None or self.expires_in_seconds is None:
                raise ValueError("READY jobs require result metadata and expiry")
        elif self.result is not None:
            raise ValueError("result metadata is only available for READY jobs")

        if self.state == "FAILED":
            if self.error is None:
                raise ValueError("FAILED jobs require a sanitized error code")
        elif self.error is not None:
            raise ValueError("error metadata is only available for FAILED jobs")

        if self.state == "QUEUED":
            if self.queue_position is None:
                raise ValueError("QUEUED jobs require a queue position")
        elif self.queue_position is not None:
            raise ValueError("queue position is only available for QUEUED jobs")
        return self


class AckResponse(StrictSchema):
    job_id: StrictStr
    state: Literal["PURGED"] = "PURGED"


class ErrorDetail(StrictSchema):
    code: StrictStr
    message: Literal["request rejected"] = "request rejected"
    trace_id: StrictStr


class ErrorResponse(StrictSchema):
    error: ErrorDetail
