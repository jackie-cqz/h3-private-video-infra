"""Fail-closed compiler for the fixed single-image MiniMax H3 I2V graph."""

from __future__ import annotations

import copy
import hashlib
import json
import secrets
from collections.abc import Collection, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from app.comfy.workflow_compiler import (
    AUDIO_VAE_MODEL,
    DEFAULT_CALLBACK_HOST,
    DEFAULT_CALLBACK_PORT,
    DIFFUSION_MODEL,
    FP8_DIFFUSION_MODEL,
    FORBIDDEN_NODE_TYPES,
    TEXT_ENCODER_MODEL,
    VIDEO_VAE_MODEL,
    CompiledWorkflow,
    CompiledWorkflowValidationError,
    InvalidWorkflowParameters,
    PrivateCallbackToken,
    T2VModelVariant,
    T2VWorkflowParameters,
    TemplateIntegrityError,
    WorkflowCompilerError,
    WorkflowNotReadyError,
)
from app.worker.asset_server import ASSET_HOST, ASSET_PORT, PrivateAssetToken


I2V_TEMPLATE_ID: Final[str] = "h3_i2v_v1"
I2V_TEMPLATE_SCHEMA_VERSION: Final[int] = 1
I2V_TEMPLATE_SHA256: Final[str] = (
    "dc78c288fa99572bed4214389f266b110e197aff6c8aee1aa1537c8c2ad17e5d"
)
I2V_OFFICIAL_TEMPLATE_URL: Final[str] = (
    "https://raw.githubusercontent.com/Comfy-Org/workflow_templates/"
    "main/templates/video_minimax_h3_i2v.json"
)
I2V_OFFICIAL_TEMPLATE_SHA256: Final[str] = (
    "bb71aecdd3c0b62e56eafe03acb14d1cfeabec7072eaed9cbdf473c2aaf73009"
)
DEFAULT_I2V_TEMPLATE_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "workflows" / "h3_i2v_v1.json"
)
MAX_TEMPLATE_BYTES: Final[int] = 64 * 1024


class I2VWorkflowParameters(T2VWorkflowParameters):
    """The I2V public scalar surface; the image is a separate capability."""


_NODE_SCHEMAS: Final[Mapping[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        "6": ("UNETLoader", frozenset({"unet_name", "weight_dtype"})),
        "13": ("CLIPLoader", frozenset({"clip_name", "type", "device"})),
        "11": ("VAELoader", frozenset({"vae_name"})),
        "24": ("VAELoader", frozenset({"vae_name"})),
        "105": ("PrivateMemoryAssetLoad", frozenset({"asset_token"})),
        "104": (
            "MiniMaxH3ImageToVideo",
            frozenset(
                {"clip", "vae", "prompt", "width", "height", "length", "first_frame"}
            ),
        ),
        "15": ("RandomNoise", frozenset({"noise_seed"})),
        "17": ("KSamplerSelect", frozenset({"sampler_name"})),
        "9": (
            "BasicScheduler",
            frozenset({"model", "scheduler", "steps", "denoise"}),
        ),
        "16": ("BasicGuider", frozenset({"model", "conditioning"})),
        "14": (
            "SamplerCustomAdvanced",
            frozenset({"noise", "guider", "sampler", "sigmas", "latent_image"}),
        ),
        "10": ("VAEDecode", frozenset({"samples", "vae"})),
        "23": ("VAEDecodeAudio", frozenset({"samples", "vae"})),
        "91": ("CreateVideo", frozenset({"images", "audio", "fps", "bit_depth"})),
        "93": ("PrivateProgressBridge", frozenset({"video", "callback_token"})),
        "92": (
            "PrivateVideoStreamOutput",
            frozenset({"video", "callback_token", "audio_enabled"}),
        ),
    }
)

I2V_ALLOWED_NODE_TYPES: Final[frozenset[str]] = frozenset(
    class_type for class_type, _inputs in _NODE_SCHEMAS.values()
)
I2V_REQUIRED_NODE_TYPES: Final[frozenset[str]] = I2V_ALLOWED_NODE_TYPES
I2V_REQUIRED_PRIVATE_NODE_TYPES: Final[frozenset[str]] = frozenset(
    {"PrivateMemoryAssetLoad", "PrivateProgressBridge", "PrivateVideoStreamOutput"}
)

_MUTABLE_SLOTS: Final[Mapping[str, tuple[tuple[str, str], ...]]] = MappingProxyType(
    {
        "prompt": (("104", "prompt"),),
        "width": (("104", "width"),),
        "height": (("104", "height"),),
        "frame_count": (("104", "length"),),
        "seed": (("15", "noise_seed"),),
        "steps": (("9", "steps"),),
        "audio": (("92", "audio_enabled"),),
        "private_callback_token": (
            ("93", "callback_token"),
            ("92", "callback_token"),
        ),
        "private_asset_token": (("105", "asset_token"),),
    }
)
_MUTABLE_SLOT_SET = frozenset(slot for slots in _MUTABLE_SLOTS.values() for slot in slots)
_PLACEHOLDERS: Final[Mapping[str, object]] = MappingProxyType(
    {
        "prompt": "__H3_PRIVATE_PROMPT__",
        "width": "__H3_PRIVATE_WIDTH__",
        "height": "__H3_PRIVATE_HEIGHT__",
        "frame_count": "__H3_PRIVATE_FRAME_COUNT__",
        "seed": "__H3_PRIVATE_SEED__",
        "steps": "__H3_PRIVATE_STEPS__",
        "audio": "__H3_PRIVATE_AUDIO_ENABLED__",
        "private_callback_token": "__H3_PRIVATE_CALLBACK_TOKEN__",
        "private_asset_token": "__H3_PRIVATE_ASSET_TOKEN__",
    }
)
_STATIC_INPUTS: Final[Mapping[str, Mapping[str, object]]] = MappingProxyType(
    {
        "6": {"unet_name": DIFFUSION_MODEL, "weight_dtype": "default"},
        "13": {
            "clip_name": TEXT_ENCODER_MODEL,
            "type": "minimax",
            "device": "default",
        },
        "11": {"vae_name": VIDEO_VAE_MODEL},
        "24": {"vae_name": AUDIO_VAE_MODEL},
        "105": {},
        "104": {
            "clip": ["13", 0],
            "vae": ["11", 0],
            "first_frame": ["105", 0],
        },
        "15": {},
        "17": {"sampler_name": "res_multistep"},
        "9": {"model": ["6", 0], "scheduler": "simple", "denoise": 1.0},
        "16": {"model": ["6", 0], "conditioning": ["104", 0]},
        "14": {
            "noise": ["15", 0],
            "guider": ["16", 0],
            "sampler": ["17", 0],
            "sigmas": ["9", 0],
            "latent_image": ["104", 1],
        },
        "10": {"samples": ["14", 0], "vae": ["11", 0]},
        "23": {"samples": ["14", 0], "vae": ["24", 0]},
        "91": {"images": ["10", 0], "audio": ["23", 0], "fps": 24.0, "bit_depth": 8},
        "93": {"video": ["91", 0]},
        "92": {"video": ["93", 0]},
    }
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TemplateIntegrityError()
        result[key] = value
    return result


def _manifest_mutable_inputs() -> dict[str, object]:
    return {
        name: ([list(slot) for slot in slots] if len(slots) > 1 else list(slots[0]))
        for name, slots in _MUTABLE_SLOTS.items()
    }


def _as_graph(value: object, *, template: bool) -> dict[str, dict[str, Any]]:
    error = TemplateIntegrityError if template else CompiledWorkflowValidationError
    if not isinstance(value, dict) or set(value) != set(_NODE_SCHEMAS):
        raise error()
    graph: dict[str, dict[str, Any]] = value
    for node_id, (node_type, inputs) in _NODE_SCHEMAS.items():
        node = graph.get(node_id)
        if (
            not isinstance(node, dict)
            or set(node) != {"class_type", "inputs"}
            or node.get("class_type") != node_type
            or not isinstance(node.get("inputs"), dict)
            or frozenset(node["inputs"]) != inputs
        ):
            raise error()
    return graph


class I2VWorkflowCompiler:
    """Compile only the digest-pinned single-image H3 graph."""

    def __init__(
        self,
        *,
        template_path: Path = DEFAULT_I2V_TEMPLATE_PATH,
        available_node_types: Collection[str] | None = None,
        model_variant: T2VModelVariant = T2VModelVariant.INT8_CONVROT,
    ) -> None:
        if not isinstance(model_variant, T2VModelVariant):
            raise ValueError("model variant is invalid")
        self._model_variant = model_variant
        self._available_node_types = self._normalize_nodes(available_node_types)
        self._template_prompt = self._load_and_validate(Path(template_path))

    @property
    def template_id(self) -> str:
        return I2V_TEMPLATE_ID

    @property
    def required_node_types(self) -> frozenset[str]:
        return I2V_REQUIRED_NODE_TYPES

    @property
    def model_variant(self) -> T2VModelVariant:
        return self._model_variant

    @staticmethod
    def _normalize_nodes(values: Collection[str] | None) -> frozenset[str] | None:
        if values is None:
            return None
        if isinstance(values, (str, bytes)) or len(values) > 4096:
            raise ValueError("available node types are invalid")
        normalized = frozenset(values)
        if any(
            not isinstance(value, str)
            or not value
            or len(value) > 128
            or not value.replace("_", "a").isalnum()
            for value in normalized
        ):
            raise ValueError("available node types are invalid")
        return normalized

    @staticmethod
    def _load_and_validate(path: Path) -> dict[str, dict[str, Any]]:
        try:
            raw = path.read_bytes()
        except OSError:
            raise TemplateIntegrityError() from None
        if not 1 <= len(raw) <= MAX_TEMPLATE_BYTES or not secrets.compare_digest(
            hashlib.sha256(raw).hexdigest(), I2V_TEMPLATE_SHA256
        ):
            raise TemplateIntegrityError()
        try:
            document = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except TemplateIntegrityError:
            raise
        except Exception:
            raise TemplateIntegrityError() from None
        if not isinstance(document, dict) or set(document) != {"manifest", "prompt"}:
            raise TemplateIntegrityError()
        manifest = document.get("manifest")
        if not isinstance(manifest, dict) or manifest != {
            "schema_version": I2V_TEMPLATE_SCHEMA_VERSION,
            "template_id": I2V_TEMPLATE_ID,
            "mode": "i2v",
            "format": "comfyui_api_prompt",
            "runtime_status": "requires_private_nodes",
            "official_source": {
                "url": I2V_OFFICIAL_TEMPLATE_URL,
                "content_length": 44684,
                "sha256": I2V_OFFICIAL_TEMPLATE_SHA256,
                "note": (
                    "Converted from the official single-image I2V UI workflow; "
                    "LoadImage and SaveVideo are replaced by private memory-only nodes."
                ),
            },
            "fixed_models": {
                "diffusion": DIFFUSION_MODEL,
                "text_encoder": TEXT_ENCODER_MODEL,
                "video_vae": VIDEO_VAE_MODEL,
                "audio_vae": AUDIO_VAE_MODEL,
            },
            "asset": {
                "host": ASSET_HOST,
                "port": ASSET_PORT,
                "client_configurable": False,
                "role": "input_image",
            },
            "mutable_inputs": _manifest_mutable_inputs(),
            "required_private_nodes": {
                "PrivateMemoryAssetLoad": "runtime_required",
                "PrivateProgressBridge": "runtime_required",
                "PrivateVideoStreamOutput": "runtime_required",
            },
            "forbidden_capabilities": [
                "arbitrary_node_graph",
                "client_model_selection",
                "client_path_selection",
                "file_input",
                "file_output",
                "client_controlled_network_request",
                "preview",
                "python_expression",
                "shell_execution",
            ],
        }:
            raise TemplateIntegrityError()
        graph = _as_graph(document.get("prompt"), template=True)
        for name, slots in _MUTABLE_SLOTS.items():
            for node_id, input_name in slots:
                if graph[node_id]["inputs"].get(input_name) != _PLACEHOLDERS[name]:
                    raise TemplateIntegrityError()
        for node_id, expected_static in _STATIC_INPUTS.items():
            actual = {
                key: value
                for key, value in graph[node_id]["inputs"].items()
                if (node_id, key) not in _MUTABLE_SLOT_SET
            }
            if actual != expected_static:
                raise TemplateIntegrityError()
        I2VWorkflowCompiler._validate_links(graph, TemplateIntegrityError)
        if any(node["class_type"] in FORBIDDEN_NODE_TYPES for node in graph.values()):
            raise TemplateIntegrityError()
        return copy.deepcopy(graph)

    @staticmethod
    def _validate_links(
        graph: dict[str, dict[str, Any]],
        error: type[WorkflowCompilerError],
    ) -> None:
        for node_id, node in graph.items():
            for input_name, value in node["inputs"].items():
                if (node_id, input_name) in _MUTABLE_SLOT_SET:
                    continue
                if isinstance(value, list) and (
                    len(value) != 2
                    or not isinstance(value[0], str)
                    or value[0] not in graph
                    or type(value[1]) is not int
                    or value[1] < 0
                ):
                    raise error()

    def assert_worker_compatible(
        self,
        available_node_types: Collection[str] | None = None,
    ) -> None:
        active = self._normalize_nodes(available_node_types)
        if active is None:
            active = self._available_node_types
        if active is None:
            raise WorkflowNotReadyError(I2V_REQUIRED_NODE_TYPES)
        missing = I2V_REQUIRED_NODE_TYPES.difference(active)
        if missing:
            raise WorkflowNotReadyError(missing)

    def compile(
        self,
        parameters: I2VWorkflowParameters,
        *,
        callback_token: PrivateCallbackToken,
        asset_token: PrivateAssetToken,
        available_node_types: Collection[str] | None = None,
    ) -> CompiledWorkflow:
        if not isinstance(parameters, I2VWorkflowParameters):
            raise InvalidWorkflowParameters()
        if not isinstance(callback_token, PrivateCallbackToken) or not isinstance(
            asset_token, PrivateAssetToken
        ):
            raise InvalidWorkflowParameters()
        self.assert_worker_compatible(available_node_types)
        graph = copy.deepcopy(self._template_prompt)
        values: dict[str, object] = {
            "prompt": parameters.prompt,
            "width": parameters.width,
            "height": parameters.height,
            "frame_count": parameters.frame_count,
            "seed": parameters.seed,
            "steps": parameters.steps,
            "audio": parameters.audio,
            "private_callback_token": callback_token.get_secret_value(),
            "private_asset_token": asset_token.get_secret_value(),
        }
        graph["6"]["inputs"]["unet_name"] = self._model_variant.filename
        for name, slots in _MUTABLE_SLOTS.items():
            for node_id, input_name in slots:
                graph[node_id]["inputs"][input_name] = values[name]
        self._validate_compiled(graph, values)
        serialized = json.dumps(
            graph,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return CompiledWorkflow(
            template_id=I2V_TEMPLATE_ID,
            frame_count=parameters.frame_count,
            callback_host=DEFAULT_CALLBACK_HOST,
            callback_port=DEFAULT_CALLBACK_PORT,
            _prompt_json=serialized,
        )

    def _validate_compiled(
        self,
        graph: dict[str, dict[str, Any]],
        values: Mapping[str, object],
    ) -> None:
        graph = _as_graph(graph, template=False)
        expected_dynamic = {
            slot: values[name] for name, slots in _MUTABLE_SLOTS.items() for slot in slots
        }
        for node_id, node in graph.items():
            if node["class_type"] in FORBIDDEN_NODE_TYPES:
                raise CompiledWorkflowValidationError()
            for input_name, value in node["inputs"].items():
                slot = (node_id, input_name)
                expected = expected_dynamic.get(
                    slot, self._template_prompt[node_id]["inputs"][input_name]
                )
                if slot == ("6", "unet_name"):
                    expected = self._model_variant.filename
                if type(value) is not type(expected) or value != expected:
                    raise CompiledWorkflowValidationError()
        self._validate_links(graph, CompiledWorkflowValidationError)


__all__ = [
    "DEFAULT_I2V_TEMPLATE_PATH",
    "I2V_ALLOWED_NODE_TYPES",
    "I2V_OFFICIAL_TEMPLATE_SHA256",
    "I2V_OFFICIAL_TEMPLATE_URL",
    "I2V_REQUIRED_NODE_TYPES",
    "I2V_REQUIRED_PRIVATE_NODE_TYPES",
    "I2V_TEMPLATE_ID",
    "I2V_TEMPLATE_SHA256",
    "I2VWorkflowCompiler",
    "I2VWorkflowParameters",
]
