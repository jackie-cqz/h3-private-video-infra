from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.schemas import (
    MAX_IMAGE_BYTES,
    AckRequest,
    AckResponse,
    AssetSlotResponse,
    AudioResultInfo,
    CreateJobRequest,
    CreateJobResponse,
    JobResponse,
    ResultInfo,
    SanitizedJobError,
)


def valid_create(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "mode": "t2v",
        "prompt": "a quiet lake",
        "width": 768,
        "height": 768,
        "duration_seconds": 5,
        "steps": 30,
        "seed": 0,
        "audio": True,
    }
    body.update(overrides)
    return body


def test_create_accepts_only_the_public_square_resolution() -> None:
    request = CreateJobRequest.model_validate(valid_create(width=768, height=768))
    assert (request.width, request.height) == (768, 768)


@pytest.mark.parametrize("duration", [5, 10, 15])
def test_create_accepts_supported_durations(duration: int) -> None:
    assert CreateJobRequest.model_validate(
        valid_create(duration_seconds=duration)
    ).duration_seconds == duration


@pytest.mark.parametrize("mode", ["t2v", "i2v"])
def test_create_accepts_supported_modes(mode: str) -> None:
    assert CreateJobRequest.model_validate(valid_create(mode=mode)).mode == mode


def test_prompt_limit_is_utf8_bytes_and_value_is_not_modified() -> None:
    exact_limit = ("你" * 10_922) + "aa"  # 32,768 UTF-8 bytes.
    request = CreateJobRequest.model_validate(valid_create(prompt=exact_limit))
    assert request.prompt == exact_limit

    spaced_decomposed = "  e\u0301  "
    assert CreateJobRequest.model_validate(
        valid_create(prompt=spaced_decomposed)
    ).prompt == spaced_decomposed

    with pytest.raises(ValidationError):
        CreateJobRequest.model_validate(valid_create(prompt=exact_limit + "x"))


@pytest.mark.parametrize("prompt", ["", "safe\x00unsafe", "\ud800"])
def test_create_rejects_empty_nul_or_invalid_utf8_prompt(prompt: str) -> None:
    with pytest.raises(ValidationError):
        CreateJobRequest.model_validate(valid_create(prompt=prompt))


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "video"},
        {"width": 1344, "height": 768},
        {"width": 768, "height": 1344},
        {"width": 1344, "height": 1344},
        {"width": 768, "height": 1344, "duration_seconds": 6},
        {"steps": 0},
        {"steps": 101},
        {"seed": -1},
        {"seed": 2**63},
    ],
)
def test_create_rejects_values_outside_capabilities(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CreateJobRequest.model_validate(valid_create(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"width": "768"},
        {"height": 768.0},
        {"duration_seconds": True},
        {"steps": "30"},
        {"steps": 30.0},
        {"seed": False},
        {"audio": 1},
        {"prompt": 123},
    ],
)
def test_create_never_coerces_wire_types(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CreateJobRequest.model_validate(valid_create(**overrides))


def test_create_rejects_missing_and_unknown_control_fields() -> None:
    missing = valid_create()
    del missing["prompt"]
    with pytest.raises(ValidationError):
        CreateJobRequest.model_validate(missing)

    for field in ("workflow", "path", "model", "url", "filename"):
        with pytest.raises(ValidationError):
            CreateJobRequest.model_validate(valid_create(**{field: "forbidden"}))


def test_ack_validates_format_but_not_result_equality() -> None:
    ack = AckRequest.model_validate({"size_bytes": 0})
    assert ack.size_bytes == 0


@pytest.mark.parametrize(
    "body",
    [
        {"size_bytes": -1},
        {"size_bytes": "1"},
        {"size_bytes": 1.0},
        {"size_bytes": True},
        {"size_bytes": 1, "sha256": "a" * 64},
        {},
    ],
)
def test_ack_rejects_malformed_payloads(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AckRequest.model_validate(body)


def test_create_response_models_t2v_and_i2v_slots() -> None:
    t2v = CreateJobResponse(job_id="j-t2v")
    assert t2v.model_dump() == {
        "job_id": "j-t2v",
        "state": "CREATED",
        "assets": [],
    }

    i2v = CreateJobResponse(
        job_id="j-i2v",
        assets=[
            AssetSlotResponse(
                asset_id="asset-opaque",
                role="input_image",
                state="EMPTY",
            )
        ],
    )
    assert i2v.assets[0].max_size_bytes == MAX_IMAGE_BYTES


def test_job_response_enforces_state_specific_metadata() -> None:
    result = ResultInfo(
        size_bytes=100,
        sha256="a" * 64,
        width=768,
        height=768,
        storage_mode="memory",
        audio=AudioResultInfo(
            present=True,
            codec="aac-lc",
            sample_rate_hz=32000,
            channels=2,
        ),
    )
    ready = JobResponse(
        job_id="job",
        state="READY",
        mode="t2v",
        result=result,
        expires_in_seconds=600,
    )
    assert ready.result == result

    failed = JobResponse(
        job_id="job",
        state="FAILED",
        mode="t2v",
        error=SanitizedJobError(code="GENERATION_FAILED"),
    )
    assert failed.error is not None

    with pytest.raises(ValidationError):
        JobResponse(job_id="job", state="READY", mode="t2v")
    with pytest.raises(ValidationError):
        JobResponse(job_id="job", state="RUNNING", mode="t2v", result=result)
    with pytest.raises(ValidationError):
        JobResponse(job_id="job", state="FAILED", mode="t2v")
    with pytest.raises(ValidationError):
        JobResponse(job_id="job", state="RUNNING", mode="t2v", queue_position=1)


def test_no_audio_result_rejects_leaking_audio_metadata() -> None:
    assert AudioResultInfo(present=False).codec is None
    with pytest.raises(ValidationError):
        AudioResultInfo(present=False, codec="aac-lc")


def test_ack_response_is_always_purged_and_forbids_extra_data() -> None:
    assert AckResponse(job_id="job").model_dump() == {
        "job_id": "job",
        "state": "PURGED",
    }
    with pytest.raises(ValidationError):
        AckResponse.model_validate(
            {"job_id": "job", "state": "PURGED", "sha256": "a" * 64}
        )
