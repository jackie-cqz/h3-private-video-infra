from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

import app.comfy.workflow_compiler as workflow_compiler_module
from app.comfy.workflow_compiler import (
    ALLOWED_NODE_TYPES,
    AUDIO_VAE_MODEL,
    DEFAULT_CALLBACK_HOST,
    DEFAULT_CALLBACK_PORT,
    DEFAULT_TEMPLATE_PATH,
    DIFFUSION_MODEL,
    FP8_DIFFUSION_MODEL,
    FORBIDDEN_NODE_TYPES,
    OFFICIAL_TEMPLATE_ETAG,
    OFFICIAL_TEMPLATE_SHA256,
    OFFICIAL_TEMPLATE_URL,
    REQUIRED_NODE_TYPES,
    REQUIRED_PRIVATE_NODE_TYPES,
    TEMPLATE_ID,
    TEMPLATE_SHA256,
    TEXT_ENCODER_MODEL,
    VIDEO_VAE_MODEL,
    InvalidWorkflowParameters,
    PrivateCallbackToken,
    T2VWorkflowCompiler,
    T2VModelVariant,
    T2VWorkflowParameters,
    TemplateIntegrityError,
    WorkflowNotReadyError,
    frame_count_for_duration,
)


def _token(byte: bytes = b"t") -> PrivateCallbackToken:
    encoded = base64.urlsafe_b64encode(byte * 32).decode("ascii").rstrip("=")
    return PrivateCallbackToken.from_secret(f"h3cb1.{encoded}")


def _parameters(**overrides: object) -> T2VWorkflowParameters:
    values: dict[str, object] = {
        "prompt": "雨夜里穿过霓虹街道的机器人",
        "width": 768,
        "height": 768,
        "duration_seconds": 5,
        "seed": 42,
        "steps": 20,
        "audio": True,
    }
    values.update(overrides)
    return T2VWorkflowParameters(**values)  # type: ignore[arg-type]


def _compiler(**overrides: object) -> T2VWorkflowCompiler:
    values: dict[str, object] = {"available_node_types": REQUIRED_NODE_TYPES}
    values.update(overrides)
    return T2VWorkflowCompiler(**values)  # type: ignore[arg-type]


def test_repository_template_is_digest_pinned_and_provenanced() -> None:
    raw = DEFAULT_TEMPLATE_PATH.read_bytes()
    document = json.loads(raw)

    assert hashlib.sha256(raw).hexdigest() == TEMPLATE_SHA256
    assert document["manifest"]["template_id"] == TEMPLATE_ID
    assert document["manifest"]["official_source"] == {
        "url": OFFICIAL_TEMPLATE_URL,
        "etag": OFFICIAL_TEMPLATE_ETAG,
        "content_length": 42197,
        "sha256": OFFICIAL_TEMPLATE_SHA256,
        "note": (
            "Converted from the official UI/subgraph workflow to API prompt "
            "format; outer SaveVideo is not included."
        ),
    }
    assert document["manifest"]["fixed_models"] == {
        "diffusion": DIFFUSION_MODEL,
        "text_encoder": TEXT_ENCODER_MODEL,
        "video_vae": VIDEO_VAE_MODEL,
        "audio_vae": AUDIO_VAE_MODEL,
    }


def test_compiler_fails_closed_until_worker_nodes_are_advertised() -> None:
    compiler = T2VWorkflowCompiler()

    with pytest.raises(WorkflowNotReadyError) as caught:
        compiler.compile(_parameters(), callback_token=_token())

    assert set(caught.value.missing_node_types) == REQUIRED_NODE_TYPES
    assert REQUIRED_PRIVATE_NODE_TYPES <= set(caught.value.missing_node_types)
    assert str(caught.value) == "workflow runtime requirements are unavailable"


def test_worker_compatibility_reports_only_missing_types() -> None:
    available = REQUIRED_NODE_TYPES - {"PrivateProgressBridge"}
    compiler = T2VWorkflowCompiler(available_node_types=available)

    with pytest.raises(WorkflowNotReadyError) as caught:
        compiler.assert_worker_compatible()

    assert caught.value.missing_node_types == ("PrivateProgressBridge",)


@pytest.mark.parametrize(
    ("duration_seconds", "frame_count"),
    [(5, 124), (10, 243), (15, 362)],
)
def test_duration_is_compiled_to_official_17k_plus_5_grid(
    duration_seconds: int,
    frame_count: int,
) -> None:
    assert frame_count_for_duration(duration_seconds) == frame_count

    compiled = _compiler().compile(
        _parameters(duration_seconds=duration_seconds),
        callback_token=_token(),
    )

    assert compiled.frame_count == frame_count
    assert compiled.to_prompt()["104"]["inputs"]["length"] == frame_count


def test_compile_replaces_only_the_frozen_scalar_surface() -> None:
    token = _token(b"c")
    token_value = token.get_secret_value()
    parameters = _parameters(
        prompt="a literal ../../model.safetensors; $(touch /tmp/nope) {\"nodes\":[]}",
        width=768,
        height=768,
        duration_seconds=10,
        seed=(2**63) - 1,
        steps=37,
        audio=False,
    )

    compiled = _compiler().compile(parameters, callback_token=token)
    prompt = compiled.to_prompt()

    assert {node["class_type"] for node in prompt.values()} == ALLOWED_NODE_TYPES
    assert not ({node["class_type"] for node in prompt.values()} & FORBIDDEN_NODE_TYPES)
    assert prompt["104"]["inputs"] == {
        "clip": ["13", 0],
        "vae": ["11", 0],
        "prompt": parameters.prompt,
        "width": 768,
        "height": 768,
        "length": 243,
    }
    assert prompt["15"]["inputs"]["noise_seed"] == (2**63) - 1
    assert prompt["9"]["inputs"]["steps"] == 37
    assert prompt["92"]["inputs"]["audio_enabled"] is False
    assert prompt["93"]["inputs"] == {
        "video": ["91", 0],
        "callback_token": token_value,
    }
    assert prompt["92"]["inputs"] == {
        "video": ["93", 0],
        "callback_token": token_value,
        "audio_enabled": False,
    }
    assert prompt["6"]["inputs"]["unet_name"] == DIFFUSION_MODEL
    assert prompt["13"]["inputs"]["clip_name"] == TEXT_ENCODER_MODEL
    assert prompt["11"]["inputs"]["vae_name"] == VIDEO_VAE_MODEL
    assert prompt["24"]["inputs"]["vae_name"] == AUDIO_VAE_MODEL


def test_output_is_canonical_isolated_and_contains_no_unfilled_placeholder() -> None:
    compiled = _compiler().compile(_parameters(), callback_token=_token())
    first = compiled.to_prompt()
    first["6"]["class_type"] = "SaveVideo"
    second = compiled.to_prompt()

    assert second["6"]["class_type"] == "UNETLoader"
    assert compiled.to_json_bytes() == json.dumps(
        second,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    assert b"__H3_PRIVATE_" not in compiled.to_json_bytes()


def test_private_output_pipeline_has_no_path_or_client_network_surface() -> None:
    compiled = _compiler(callback_port=19188).compile(
        _parameters(audio=False), callback_token=_token()
    )
    prompt = compiled.to_prompt()

    assert prompt["91"]["class_type"] == "CreateVideo"
    assert prompt["93"]["inputs"]["video"] == ["91", 0]
    assert prompt["92"]["inputs"]["video"] == ["93", 0]
    assert compiled.callback_host == DEFAULT_CALLBACK_HOST == "127.0.0.1"
    assert compiled.callback_port == 19188
    assert all(
        key not in {"path", "filename", "url", "host", "port"}
        for node in prompt.values()
        for key in node["inputs"]
    )
    assert "SaveVideo" not in {node["class_type"] for node in prompt.values()}


def test_extra_worker_node_types_never_expand_the_compiled_allowlist() -> None:
    compiler = T2VWorkflowCompiler(
        available_node_types=REQUIRED_NODE_TYPES
        | {"SaveVideo", "PythonExecutor", "ThirdPartyNetworkNode"}
    )

    prompt = compiler.compile(_parameters(), callback_token=_token()).to_prompt()

    assert {node["class_type"] for node in prompt.values()} == ALLOWED_NODE_TYPES


def test_compiler_rejects_client_graph_and_raw_callback_token() -> None:
    compiler = _compiler()
    client_graph = {
        "prompt": "ignored",
        "workflow": {"1": {"class_type": "SaveVideo", "inputs": {}}},
        "model_path": "/srv/private/model.safetensors",
    }

    with pytest.raises(InvalidWorkflowParameters):
        compiler.compile(client_graph, callback_token=_token())  # type: ignore[arg-type]
    with pytest.raises(InvalidWorkflowParameters):
        compiler.compile(
            _parameters(), callback_token=_token().get_secret_value()  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt": ""},
        {"prompt": "nul\x00byte"},
        {"prompt": "界" * 10923},
        {"width": 1920},
        {"height": 1080},
        {"duration_seconds": 6},
        {"seed": -1},
        {"seed": 2**63},
        {"steps": 0},
        {"steps": 101},
        {"audio": 1},
        {"width": True},
    ],
)
def test_parameters_reject_values_outside_the_frozen_capability_tuple(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(InvalidWorkflowParameters):
        _parameters(**overrides)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-a-token",
        "h3cb1.short",
        "h3cb1." + ("!" * 43),
        "h3cb1." + ("a" * 87),
    ],
)
def test_private_callback_token_has_a_strict_non_path_capability_format(
    value: str,
) -> None:
    with pytest.raises(InvalidWorkflowParameters):
        PrivateCallbackToken.from_secret(value)


def test_secrets_are_hidden_from_value_object_representations() -> None:
    token = _token(b"z")
    secret = token.get_secret_value()
    parameters = _parameters(prompt="private prompt")
    compiled = _compiler().compile(parameters, callback_token=token)

    assert secret not in repr(token)
    assert secret not in repr(compiled)
    assert parameters.prompt not in repr(parameters)
    assert parameters.prompt not in repr(compiled)


@pytest.mark.parametrize("callback_port", [0, 65536, True, "9188"])
def test_callback_port_is_trusted_runtime_configuration_only(
    callback_port: object,
) -> None:
    with pytest.raises(ValueError, match="callback port is invalid"):
        T2VWorkflowCompiler(
            available_node_types=REQUIRED_NODE_TYPES,
            callback_port=callback_port,  # type: ignore[arg-type]
        )


def test_any_template_change_fails_before_graph_compilation(tmp_path: Path) -> None:
    raw = DEFAULT_TEMPLATE_PATH.read_bytes()
    tampered = raw.replace(
        b'"PrivateProgressBridge"', b'"SaveVideo            "', 1
    )
    assert len(tampered) == len(raw)
    path = tmp_path / "tampered-workflow.json"
    path.write_bytes(tampered)

    with pytest.raises(
        TemplateIntegrityError,
        match="workflow template integrity check failed",
    ):
        T2VWorkflowCompiler(
            template_path=path,
            available_node_types=REQUIRED_NODE_TYPES,
        )


def test_repinning_digest_cannot_authorize_model_or_path_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = json.loads(DEFAULT_TEMPLATE_PATH.read_bytes())
    document["prompt"]["6"]["inputs"]["unet_name"] = "/tmp/client-model.safetensors"
    path = tmp_path / "repinned-malicious-workflow.json"
    raw = json.dumps(document, separators=(",", ":")).encode("utf-8")
    path.write_bytes(raw)
    monkeypatch.setattr(
        workflow_compiler_module,
        "TEMPLATE_SHA256",
        hashlib.sha256(raw).hexdigest(),
    )

    with pytest.raises(TemplateIntegrityError):
        T2VWorkflowCompiler(
            template_path=path,
            available_node_types=REQUIRED_NODE_TYPES,
        )


def test_default_loopback_callback_metadata_is_not_client_controlled() -> None:
    compiled = _compiler().compile(_parameters(), callback_token=_token())

    assert compiled.callback_host == DEFAULT_CALLBACK_HOST
    assert compiled.callback_port == DEFAULT_CALLBACK_PORT


def test_operator_can_select_only_the_reviewed_fp8_fallback() -> None:
    compiled = _compiler(model_variant=T2VModelVariant.FP8_SCALED).compile(
        _parameters(), callback_token=_token()
    )

    assert compiled.to_prompt()["6"]["inputs"]["unet_name"] == FP8_DIFFUSION_MODEL


@pytest.mark.parametrize("variant", ["fp8_scaled", "client-model", None])
def test_model_variant_requires_the_trusted_enum(variant: object) -> None:
    with pytest.raises(ValueError, match="model variant is invalid"):
        _compiler(model_variant=variant)
