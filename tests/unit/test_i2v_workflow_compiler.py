from __future__ import annotations

import hashlib
import json

import pytest

import app.comfy.i2v_workflow_compiler as module
from app.comfy.i2v_workflow_compiler import (
    DEFAULT_I2V_TEMPLATE_PATH,
    I2V_ALLOWED_NODE_TYPES,
    I2V_OFFICIAL_TEMPLATE_SHA256,
    I2V_REQUIRED_NODE_TYPES,
    I2V_REQUIRED_PRIVATE_NODE_TYPES,
    I2V_TEMPLATE_ID,
    I2V_TEMPLATE_SHA256,
    I2VWorkflowCompiler,
    I2VWorkflowParameters,
)
from app.comfy.workflow_compiler import (
    FORBIDDEN_NODE_TYPES,
    FP8_DIFFUSION_MODEL,
    InvalidWorkflowParameters,
    PrivateCallbackToken,
    T2VModelVariant,
    TemplateIntegrityError,
    WorkflowNotReadyError,
)
from app.worker.asset_server import PrivateAssetToken


def _parameters(**overrides: object) -> I2VWorkflowParameters:
    values: dict[str, object] = {
        "prompt": "让参考图中的主体自然地缓慢转头",
        "width": 768,
        "height": 768,
        "duration_seconds": 5,
        "seed": 7,
        "steps": 20,
        "audio": False,
    }
    values.update(overrides)
    return I2VWorkflowParameters(**values)  # type: ignore[arg-type]


def _compiler() -> I2VWorkflowCompiler:
    return I2VWorkflowCompiler(
        available_node_types=I2V_REQUIRED_NODE_TYPES,
        model_variant=T2VModelVariant.FP8_SCALED,
    )


def test_i2v_template_is_digest_pinned_and_derived_from_official_graph() -> None:
    raw = DEFAULT_I2V_TEMPLATE_PATH.read_bytes()
    document = json.loads(raw)

    assert hashlib.sha256(raw).hexdigest() == I2V_TEMPLATE_SHA256
    assert document["manifest"]["template_id"] == I2V_TEMPLATE_ID
    assert document["manifest"]["official_source"]["sha256"] == I2V_OFFICIAL_TEMPLATE_SHA256
    assert document["manifest"]["asset"] == {
        "host": "127.0.0.1",
        "port": 9189,
        "client_configurable": False,
        "role": "input_image",
    }


def test_compiled_i2v_graph_has_only_private_memory_input_and_output() -> None:
    callback = PrivateCallbackToken.issue()
    asset = PrivateAssetToken.issue()
    compiled = _compiler().compile(
        _parameters(width=768, height=768, duration_seconds=10),
        callback_token=callback,
        asset_token=asset,
    )
    prompt = compiled.to_prompt()

    assert {node["class_type"] for node in prompt.values()} == I2V_ALLOWED_NODE_TYPES
    assert not ({node["class_type"] for node in prompt.values()} & FORBIDDEN_NODE_TYPES)
    assert prompt["105"] == {
        "class_type": "PrivateMemoryAssetLoad",
        "inputs": {"asset_token": asset.get_secret_value()},
    }
    assert prompt["104"]["inputs"]["first_frame"] == ["105", 0]
    assert prompt["104"]["inputs"]["length"] == 243
    assert prompt["6"]["inputs"]["unet_name"] == FP8_DIFFUSION_MODEL
    assert b"__H3_PRIVATE_" not in compiled.to_json_bytes()
    assert all(
        key not in {"path", "filename", "url", "host", "port"}
        for node in prompt.values()
        for key in node["inputs"]
    )


def test_i2v_compiler_fails_closed_without_all_three_private_nodes() -> None:
    compiler = I2VWorkflowCompiler(
        available_node_types=I2V_REQUIRED_NODE_TYPES - {"PrivateMemoryAssetLoad"}
    )
    with pytest.raises(WorkflowNotReadyError) as caught:
        compiler.compile(
            _parameters(),
            callback_token=PrivateCallbackToken.issue(),
            asset_token=PrivateAssetToken.issue(),
        )
    assert caught.value.missing_node_types == ("PrivateMemoryAssetLoad",)
    assert I2V_REQUIRED_PRIVATE_NODE_TYPES <= I2V_REQUIRED_NODE_TYPES


def test_i2v_compiler_rejects_wrong_parameter_or_raw_asset_token() -> None:
    compiler = _compiler()
    with pytest.raises(InvalidWorkflowParameters):
        compiler.compile(
            object(),  # type: ignore[arg-type]
            callback_token=PrivateCallbackToken.issue(),
            asset_token=PrivateAssetToken.issue(),
        )
    with pytest.raises(InvalidWorkflowParameters):
        compiler.compile(
            _parameters(),
            callback_token=PrivateCallbackToken.issue(),
            asset_token=PrivateAssetToken.issue().get_secret_value(),  # type: ignore[arg-type]
        )


def test_repinning_digest_does_not_authorize_loadimage(tmp_path, monkeypatch) -> None:
    document = json.loads(DEFAULT_I2V_TEMPLATE_PATH.read_bytes())
    document["prompt"]["105"]["class_type"] = "LoadImage"
    raw = json.dumps(document, separators=(",", ":")).encode()
    path = tmp_path / "tampered.json"
    path.write_bytes(raw)
    monkeypatch.setattr(module, "I2V_TEMPLATE_SHA256", hashlib.sha256(raw).hexdigest())

    with pytest.raises(TemplateIntegrityError):
        I2VWorkflowCompiler(
            template_path=path,
            available_node_types=I2V_REQUIRED_NODE_TYPES,
        )
