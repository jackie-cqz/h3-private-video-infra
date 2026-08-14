"""Validated, secret-free runtime configuration.

Secrets intentionally do not live in :class:`RuntimeSettings`.  Production
credentials are loaded from a protected file (normally a systemd credential
mounted on tmpfs) by :mod:`app.core.auth`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class WorkerBackend(StrEnum):
    """Trusted process-level executor selection.

    This value is never accepted from the HTTP API.  ``COMFY`` selects the
    single loopback-only M2 worker; ``MOCK`` preserves the M1 test/development
    behaviour.
    """

    MOCK = "mock"
    COMFY = "comfy"


class ComfyModelVariant(StrEnum):
    """Pinned H3 diffusion model selected by an operator at process start."""

    INT8_CONVROT = "int8_convrot"
    FP8_SCALED = "fp8_scaled"


class ResultStorageMode(StrEnum):
    """Deployment-level storage for the final encoded MP4 only."""

    MEMORY = "memory"
    PERSISTENT = "persistent"


class SettingsError(RuntimeError):
    """A configuration failure whose message is safe to expose to operators."""


class RuntimeSettings(BaseModel):
    """Immutable configuration shared by the single Gateway process."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        strict=True,
        validate_default=True,
    )

    environment: Environment = Environment.DEVELOPMENT
    service_name: str = "h3-private-gateway"
    version: str = "0.1.0"

    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8000, ge=1, le=65535)
    worker_processes: int = Field(default=1, ge=1)
    debug: bool = False
    access_log: bool = False

    worker_backend: WorkerBackend = WorkerBackend.MOCK
    comfy_model_variant: ComfyModelVariant = ComfyModelVariant.FP8_SCALED
    comfy_port: int = Field(default=8188, ge=1, le=65535)
    comfy_worker_count: int = Field(default=1, ge=1, le=4)

    credentials_file: Path | None = Field(default=None, repr=False)

    request_rate_capacity: int = Field(default=60, ge=1, le=100_000)
    request_rate_refill_per_second: float = Field(default=1.0, gt=0, le=10_000)
    rate_limit_max_keys: int = Field(default=1024, ge=1, le=100_000)
    max_queue_size: int = Field(default=16, ge=1, le=16)
    max_owner_submitted_jobs: int = Field(default=8, ge=1, le=8)
    max_token_running_jobs: int = Field(default=4, ge=1, le=4)
    max_result_readers: int = Field(default=4, ge=1, le=32)

    # DEC-017 target-host profile.  These are absolute cgroup-aware bytes,
    # never percentages of swap-inclusive virtual memory.
    memory_minimum_effective_bytes: int = Field(
        default=384 * 1024 * 1024 * 1024,
        ge=64 * 1024 * 1024 * 1024,
    )
    memory_pressure_available_bytes: int = Field(
        default=160 * 1024 * 1024 * 1024,
        ge=1,
    )
    memory_critical_available_bytes: int = Field(
        default=96 * 1024 * 1024 * 1024,
        ge=1,
    )
    memory_emergency_available_bytes: int = Field(
        default=64 * 1024 * 1024 * 1024,
        ge=1,
    )
    memory_recovery_hysteresis_bytes: int = Field(
        default=16 * 1024 * 1024 * 1024,
        ge=1,
    )
    memory_recovery_samples: int = Field(default=3, ge=1, le=60)
    memory_poll_interval_seconds: float = Field(default=2.0, gt=0, le=60)
    memory_pressure_result_ttl_seconds: int = Field(default=120, ge=1, le=600)
    memory_pressure_large_asset_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=1,
        le=32 * 1024 * 1024,
    )

    result_storage_mode: ResultStorageMode = ResultStorageMode.MEMORY
    result_storage_directory: Path | None = Field(default=None, repr=False)
    result_storage_quota_bytes: int = Field(
        default=8 * 1024 * 1024 * 1024,
        ge=512 * 1024 * 1024,
        le=1024 * 1024 * 1024 * 1024,
    )
    result_storage_min_free_bytes: int = Field(
        default=1024 * 1024 * 1024,
        ge=0,
        le=1024 * 1024 * 1024 * 1024,
    )

    result_ttl_seconds: int = Field(default=600, ge=1, le=600)
    tombstone_ttl_seconds: int = Field(default=30, ge=1, le=30)
    max_prompt_utf8_bytes: int = Field(
        default=32 * 1024,
        ge=32 * 1024,
        le=32 * 1024,
    )
    max_asset_bytes: int = Field(default=32 * 1024 * 1024, ge=1, le=32 * 1024 * 1024)
    max_job_asset_bytes: int = Field(
        default=64 * 1024 * 1024,
        ge=1,
        le=64 * 1024 * 1024,
    )
    max_result_bytes: int = Field(
        default=512 * 1024 * 1024,
        ge=1,
        le=512 * 1024 * 1024,
    )
    max_event_buffer_bytes: int = Field(
        default=1024 * 1024,
        ge=64 * 1024,
        le=1024 * 1024,
    )

    @field_validator("service_name", "version", "bind_host")
    @classmethod
    def validate_short_text(cls, value: str) -> str:
        if not value or len(value) > 128 or any(character.isspace() for character in value):
            raise ValueError("configuration text is invalid")
        return value

    @model_validator(mode="after")
    def validate_security_invariants(self) -> Self:
        if self.worker_processes != 1:
            raise ValueError("the Gateway requires exactly one worker process")
        if self.environment is Environment.PRODUCTION:
            if self.debug or self.access_log:
                raise ValueError("production debug and access logging must be disabled")
            if self.credentials_file is None:
                raise ValueError("production credentials are not configured")
            if self.worker_backend is not WorkerBackend.COMFY:
                raise ValueError("production requires the ComfyUI worker backend")
        if self.max_job_asset_bytes < self.max_asset_bytes:
            raise ValueError("the per-job asset limit cannot be smaller than one asset")
        if self.comfy_port + self.comfy_worker_count - 1 > 65535:
            raise ValueError("the ComfyUI worker port range is invalid")
        if self.result_storage_mode is ResultStorageMode.PERSISTENT:
            if self.result_storage_directory is None:
                raise ValueError("persistent result storage directory is required")
            if not self.result_storage_directory.is_absolute():
                raise ValueError("persistent result storage directory must be absolute")
        elif self.result_storage_directory is not None:
            raise ValueError("memory result storage cannot configure a directory")
        if self.result_storage_quota_bytes < self.max_result_bytes:
            raise ValueError("result storage quota cannot be smaller than one result")
        if not (
            self.memory_emergency_available_bytes
            < self.memory_critical_available_bytes
            < self.memory_pressure_available_bytes
            < self.memory_minimum_effective_bytes
        ):
            raise ValueError("memory pressure thresholds are not strictly ordered")
        if self.memory_recovery_hysteresis_bytes >= self.memory_emergency_available_bytes:
            raise ValueError("memory pressure hysteresis is invalid")
        if self.memory_pressure_large_asset_bytes > self.max_asset_bytes:
            raise ValueError("pressure asset threshold cannot exceed the asset limit")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION


_ENV_FIELDS: Final[dict[str, tuple[str, str]]] = {
    "H3_ENVIRONMENT": ("environment", "environment"),
    "H3_SERVICE_NAME": ("service_name", "string"),
    "H3_VERSION": ("version", "string"),
    "H3_BIND_HOST": ("bind_host", "string"),
    "H3_BIND_PORT": ("bind_port", "integer"),
    "H3_WORKER_PROCESSES": ("worker_processes", "integer"),
    "H3_DEBUG": ("debug", "boolean"),
    "H3_ACCESS_LOG": ("access_log", "boolean"),
    "H3_WORKER_BACKEND": ("worker_backend", "worker_backend"),
    "H3_COMFY_MODEL_VARIANT": ("comfy_model_variant", "comfy_model_variant"),
    "H3_COMFY_PORT": ("comfy_port", "integer"),
    "H3_COMFY_WORKER_COUNT": ("comfy_worker_count", "integer"),
    "H3_CREDENTIALS_FILE": ("credentials_file", "path"),
    "H3_REQUEST_RATE_CAPACITY": ("request_rate_capacity", "integer"),
    "H3_REQUEST_RATE_REFILL_PER_SECOND": (
        "request_rate_refill_per_second",
        "float",
    ),
    "H3_RATE_LIMIT_MAX_KEYS": ("rate_limit_max_keys", "integer"),
    "H3_MAX_QUEUE_SIZE": ("max_queue_size", "integer"),
    "H3_MAX_OWNER_SUBMITTED_JOBS": ("max_owner_submitted_jobs", "integer"),
    "H3_MAX_TOKEN_RUNNING_JOBS": ("max_token_running_jobs", "integer"),
    "H3_MAX_RESULT_READERS": ("max_result_readers", "integer"),
    "H3_MEMORY_MINIMUM_EFFECTIVE_BYTES": (
        "memory_minimum_effective_bytes",
        "integer",
    ),
    "H3_MEMORY_PRESSURE_AVAILABLE_BYTES": (
        "memory_pressure_available_bytes",
        "integer",
    ),
    "H3_MEMORY_CRITICAL_AVAILABLE_BYTES": (
        "memory_critical_available_bytes",
        "integer",
    ),
    "H3_MEMORY_EMERGENCY_AVAILABLE_BYTES": (
        "memory_emergency_available_bytes",
        "integer",
    ),
    "H3_MEMORY_RECOVERY_HYSTERESIS_BYTES": (
        "memory_recovery_hysteresis_bytes",
        "integer",
    ),
    "H3_MEMORY_RECOVERY_SAMPLES": ("memory_recovery_samples", "integer"),
    "H3_MEMORY_POLL_INTERVAL_SECONDS": (
        "memory_poll_interval_seconds",
        "float",
    ),
    "H3_MEMORY_PRESSURE_RESULT_TTL_SECONDS": (
        "memory_pressure_result_ttl_seconds",
        "integer",
    ),
    "H3_MEMORY_PRESSURE_LARGE_ASSET_BYTES": (
        "memory_pressure_large_asset_bytes",
        "integer",
    ),
    "H3_RESULT_STORAGE_MODE": ("result_storage_mode", "result_storage_mode"),
    "H3_RESULT_STORAGE_DIRECTORY": ("result_storage_directory", "path"),
    "H3_RESULT_STORAGE_QUOTA_BYTES": ("result_storage_quota_bytes", "integer"),
    "H3_RESULT_STORAGE_MIN_FREE_BYTES": (
        "result_storage_min_free_bytes",
        "integer",
    ),
    "H3_RESULT_TTL_SECONDS": ("result_ttl_seconds", "integer"),
    "H3_TOMBSTONE_TTL_SECONDS": ("tombstone_ttl_seconds", "integer"),
    "H3_MAX_PROMPT_UTF8_BYTES": ("max_prompt_utf8_bytes", "integer"),
    "H3_MAX_ASSET_BYTES": ("max_asset_bytes", "integer"),
    "H3_MAX_JOB_ASSET_BYTES": ("max_job_asset_bytes", "integer"),
    "H3_MAX_RESULT_BYTES": ("max_result_bytes", "integer"),
    "H3_MAX_EVENT_BUFFER_BYTES": ("max_event_buffer_bytes", "integer"),
}

_FORBIDDEN_SECRET_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "H3_API_TOKEN",
        "H3_API_TOKENS",
        "H3_TOKEN",
        "H3_TOKEN_SECRET",
    }
)


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError


def _parse_env_value(kind: str, value: str) -> Any:
    if kind == "string":
        return value
    if kind == "integer":
        return int(value, 10)
    if kind == "float":
        return float(value)
    if kind == "boolean":
        return _parse_bool(value)
    if kind == "path":
        if not value or "\x00" in value:
            raise ValueError
        return Path(value)
    if kind == "environment":
        return Environment(value.strip().lower())
    if kind == "worker_backend":
        return WorkerBackend(value.strip().lower())
    if kind == "comfy_model_variant":
        return ComfyModelVariant(value.strip().lower())
    if kind == "result_storage_mode":
        return ResultStorageMode(value.strip().lower())
    raise AssertionError("unknown internal environment parser")


def load_runtime_settings(environ: Mapping[str, str] | None = None) -> RuntimeSettings:
    """Build settings from an explicit allowlist of ``H3_*`` variables.

    Secret-bearing environment variables are rejected even in development, so
    they cannot accidentally appear in process listings, diagnostics, or crash
    reports.  Tests should construct ``TokenRecord`` objects directly.
    """

    source = os.environ if environ is None else environ
    if any(source.get(key) for key in _FORBIDDEN_SECRET_ENV_KEYS):
        raise SettingsError("plaintext token environment variables are prohibited")

    values: dict[str, Any] = {}
    try:
        for environment_key, (field_name, kind) in _ENV_FIELDS.items():
            if environment_key in source:
                values[field_name] = _parse_env_value(kind, source[environment_key])
        return RuntimeSettings.model_validate(values)
    except (TypeError, ValueError) as exc:
        raise SettingsError("invalid runtime configuration") from None


__all__ = [
    "ComfyModelVariant",
    "Environment",
    "RuntimeSettings",
    "ResultStorageMode",
    "SettingsError",
    "WorkerBackend",
    "load_runtime_settings",
]
