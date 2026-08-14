"""Fail-closed compiler for the versioned MiniMax H3 T2V workflow.

The compiler accepts business parameters, never a client-supplied node graph.
It loads one code-reviewed template, verifies its exact digest, substitutes a
small fixed set of scalar inputs, and validates the complete graph again.  The
returned prompt contains no path, model, node type, expression, or network
destination supplied by the client.

The graph is derived from Comfy-Org's official MiniMax H3 T2V UI template.  Its
file-writing ``SaveVideo`` output is deliberately replaced by the private
pass-through progress and in-memory output nodes required by the PRD.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import re
import secrets
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Self

from app.core.schemas import (
    ALLOWED_DURATIONS_SECONDS,
    ALLOWED_RESOLUTIONS,
    MAX_PROMPT_UTF8_BYTES,
)


TEMPLATE_ID: Final[str] = "h3_t2v_v1"
TEMPLATE_SCHEMA_VERSION: Final[int] = 1
TEMPLATE_SHA256: Final[str] = (
    "5da4851c5d2ec4ca0f81209f12622c025ce1d5c98b25a95ea95c23e41c2429ee"
)
OFFICIAL_TEMPLATE_SHA256: Final[str] = (
    "31ab33fdb053a7834cc866bd7aa08b887518fc656e4a796c89779c6b5e1786e6"
)
OFFICIAL_TEMPLATE_ETAG: Final[str] = (
    "e7c76e5a2b883d7aaeaeb04bab377586acabf393b0a19b7a517718164c7e81e6"
)
OFFICIAL_TEMPLATE_URL: Final[str] = (
    "https://raw.githubusercontent.com/Comfy-Org/workflow_templates/"
    "main/templates/video_minimax_h3_t2v.json"
)
DEFAULT_CALLBACK_HOST: Final[str] = "127.0.0.1"
DEFAULT_CALLBACK_PORT: Final[int] = 9188
DEFAULT_TEMPLATE_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "workflows" / "h3_t2v_v1.json"
)
MAX_TEMPLATE_BYTES: Final[int] = 64 * 1024

DIFFUSION_MODEL: Final[str] = "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
FP8_DIFFUSION_MODEL: Final[str] = "minimax_h3_fl2va_pruned_fp8_scaled.safetensors"
TEXT_ENCODER_MODEL: Final[str] = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
VIDEO_VAE_MODEL: Final[str] = "minimax_h3_video_vae_fp16.safetensors"
AUDIO_VAE_MODEL: Final[str] = "minimax_h3_audio_vae_fp32.safetensors"


class WorkflowCompilerError(RuntimeError):
    """Base error with a stable, content-free description."""


class T2VModelVariant(StrEnum):
    """Operator-selected model profile; never accepted from the public API."""

    INT8_CONVROT = "int8_convrot"
    FP8_SCALED = "fp8_scaled"

    @property
    def filename(self) -> str:
        if self is T2VModelVariant.INT8_CONVROT:
            return DIFFUSION_MODEL
        return FP8_DIFFUSION_MODEL


class TemplateIntegrityError(WorkflowCompilerError):
    """The code-reviewed template is absent, changed, or malformed."""

    def __init__(self) -> None:
        super().__init__("workflow template integrity check failed")


class InvalidWorkflowParameters(WorkflowCompilerError):
    """A typed compiler input is outside the frozen capability surface."""

    def __init__(self) -> None:
        super().__init__("workflow parameters are invalid")


class WorkflowNotReadyError(WorkflowCompilerError):
    """The Worker does not advertise every node required by this template."""

    __slots__ = ("missing_node_types",)

    def __init__(self, missing_node_types: Collection[str]) -> None:
        self.missing_node_types = tuple(sorted(missing_node_types))
        super().__init__("workflow runtime requirements are unavailable")


class CompiledWorkflowValidationError(WorkflowCompilerError):
    """The graph failed its post-substitution invariant checks."""

    def __init__(self) -> None:
        super().__init__("compiled workflow validation failed")


_NODE_SCHEMAS: Final[Mapping[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        "6": ("UNETLoader", frozenset({"unet_name", "weight_dtype"})),
        "13": ("CLIPLoader", frozenset({"clip_name", "type", "device"})),
        "11": ("VAELoader", frozenset({"vae_name"})),
        "24": ("VAELoader", frozenset({"vae_name"})),
        "104": (
            "MiniMaxH3ImageToVideo",
            frozenset({"clip", "vae", "prompt", "width", "height", "length"}),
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
        "93": (
            "PrivateProgressBridge",
            frozenset({"video", "callback_token"}),
        ),
        "92": (
            "PrivateVideoStreamOutput",
            frozenset({"video", "callback_token", "audio_enabled"}),
        ),
    }
)

ALLOWED_NODE_TYPES: Final[frozenset[str]] = frozenset(
    class_type for class_type, _ in _NODE_SCHEMAS.values()
)
REQUIRED_NODE_TYPES: Final[frozenset[str]] = ALLOWED_NODE_TYPES
REQUIRED_PRIVATE_NODE_TYPES: Final[frozenset[str]] = frozenset(
    {"PrivateProgressBridge", "PrivateVideoStreamOutput"}
)

# Defense in depth for review and regression tests.  Exact allowlisting above is
# the actual enforcement boundary; this set documents especially dangerous
# built-ins/extensions that must never appear in the compiled graph.
FORBIDDEN_NODE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "LoadAudio",
        "LoadImage",
        "LoadVideo",
        "PreviewAudio",
        "PreviewImage",
        "PreviewVideo",
        "SaveAudio",
        "SaveAudioAdvanced",
        "SaveAudioMP3",
        "SaveAudioOpus",
        "SaveImage",
        "SaveVideo",
        "SaveWEBM",
        "ComfyMathExpression",
        "PythonExecutor",
        "ShellCommand",
    }
)

_FORBIDDEN_CAPABILITIES: Final[tuple[str, ...]] = (
    "arbitrary_node_graph",
    "client_model_selection",
    "client_path_selection",
    "file_input",
    "file_output",
    "client_controlled_network_request",
    "preview",
    "python_expression",
    "shell_execution",
)

# Every non-mutable value is duplicated in code on purpose.  The template
# digest catches accidental edits; these invariants still reject a malicious
# template even if somebody mechanically re-pins its digest without reviewing
# its model selection, sampler configuration, or graph topology.
_STATIC_INPUTS: Final[Mapping[str, Mapping[str, object]]] = MappingProxyType(
    {
        "6": {
            "unet_name": DIFFUSION_MODEL,
            "weight_dtype": "default",
        },
        "13": {
            "clip_name": TEXT_ENCODER_MODEL,
            "type": "minimax",
            "device": "default",
        },
        "11": {"vae_name": VIDEO_VAE_MODEL},
        "24": {"vae_name": AUDIO_VAE_MODEL},
        "104": {"clip": ["13", 0], "vae": ["11", 0]},
        "15": {},
        "17": {"sampler_name": "res_multistep"},
        "9": {
            "model": ["6", 0],
            "scheduler": "simple",
            "denoise": 1.0,
        },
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
        "91": {
            "images": ["10", 0],
            "audio": ["23", 0],
            "fps": 24.0,
            "bit_depth": 8,
        },
        "93": {"video": ["91", 0]},
        "92": {"video": ["93", 0]},
    }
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
    }
)
_MUTABLE_SLOT_SET: Final[frozenset[tuple[str, str]]] = frozenset(
    slot for slots in _MUTABLE_SLOTS.values() for slot in slots
)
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
    }
)

_CALLBACK_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^h3cb1\.([A-Za-z0-9_-]{43,86})$"
)
_NODE_TYPE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")


def frame_count_for_duration(duration_seconds: int) -> int:
    """Convert seconds to H3's 24fps, ``17k + 5`` aligned frame count."""

    if isinstance(duration_seconds, bool) or duration_seconds not in ALLOWED_DURATIONS_SECONDS:
        raise InvalidWorkflowParameters()
    unaligned = max(5, round(duration_seconds * 24))
    return unaligned + (5 - (unaligned % 17)) % 17


def _validate_callback_secret(value: str) -> str:
    if not isinstance(value, str) or len(value) > 96:
        raise InvalidWorkflowParameters()
    match = _CALLBACK_TOKEN_PATTERN.fullmatch(value)
    if match is None:
        raise InvalidWorkflowParameters()
    encoded = match.group(1)
    try:
        padding = "=" * ((4 - len(encoded) % 4) % 4)
        decoded = base64.b64decode(
            (encoded + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise InvalidWorkflowParameters() from None
    if not 32 <= len(decoded) <= 64:
        raise InvalidWorkflowParameters()
    return value


@dataclass(frozen=True, slots=True)
class PrivateCallbackToken:
    """A trusted, process-memory-only capability injected by the Gateway."""

    _value: str = field(repr=False)

    def __post_init__(self) -> None:
        _validate_callback_secret(self._value)

    @classmethod
    def issue(cls) -> Self:
        encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        return cls(f"h3cb1.{encoded.rstrip('=')}")

    @classmethod
    def from_secret(cls, value: str) -> Self:
        """Wrap a token minted by another trusted in-process capability store."""

        return cls(value)

    def get_secret_value(self) -> str:
        return self._value


@dataclass(frozen=True, slots=True)
class T2VWorkflowParameters:
    """The complete and deliberately narrow T2V substitution surface."""

    prompt: str = field(repr=False)
    width: int
    height: int
    duration_seconds: int
    seed: int
    steps: int
    audio: bool

    def __post_init__(self) -> None:
        if not isinstance(self.prompt, str) or "\x00" in self.prompt:
            raise InvalidWorkflowParameters()
        try:
            prompt_size = len(self.prompt.encode("utf-8"))
        except UnicodeEncodeError:
            raise InvalidWorkflowParameters() from None
        if not 1 <= prompt_size <= MAX_PROMPT_UTF8_BYTES:
            raise InvalidWorkflowParameters()
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (
            self.width,
            self.height,
            self.duration_seconds,
            self.seed,
            self.steps,
        )):
            raise InvalidWorkflowParameters()
        if (self.width, self.height) not in ALLOWED_RESOLUTIONS:
            raise InvalidWorkflowParameters()
        if self.duration_seconds not in ALLOWED_DURATIONS_SECONDS:
            raise InvalidWorkflowParameters()
        if not 0 <= self.seed <= (2**63) - 1:
            raise InvalidWorkflowParameters()
        if not 1 <= self.steps <= 100:
            raise InvalidWorkflowParameters()
        if type(self.audio) is not bool:
            raise InvalidWorkflowParameters()

    @property
    def frame_count(self) -> int:
        return frame_count_for_duration(self.duration_seconds)


@dataclass(frozen=True, slots=True)
class CompiledWorkflow:
    """Immutable compiled prompt plus trusted loopback callback configuration."""

    template_id: str
    frame_count: int
    callback_host: str
    callback_port: int
    _prompt_json: bytes = field(repr=False)

    def to_prompt(self) -> dict[str, dict[str, object]]:
        """Return a fresh copy suitable for a trusted ComfyUI client."""

        value = json.loads(self._prompt_json)
        if not isinstance(value, dict):  # pragma: no cover - constructor invariant
            raise CompiledWorkflowValidationError()
        return value

    def to_json_bytes(self) -> bytes:
        """Return an immutable canonical API-prompt representation."""

        return self._prompt_json


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TemplateIntegrityError()
        result[key] = value
    return result


def _as_node_graph(value: object, *, template: bool) -> dict[str, dict[str, Any]]:
    error_type = TemplateIntegrityError if template else CompiledWorkflowValidationError
    if not isinstance(value, dict) or set(value) != set(_NODE_SCHEMAS):
        raise error_type()
    graph: dict[str, dict[str, Any]] = value
    for node_id, (expected_type, expected_inputs) in _NODE_SCHEMAS.items():
        node = graph.get(node_id)
        if not isinstance(node, dict) or set(node) != {"class_type", "inputs"}:
            raise error_type()
        if node.get("class_type") != expected_type or expected_type not in ALLOWED_NODE_TYPES:
            raise error_type()
        inputs = node.get("inputs")
        if not isinstance(inputs, dict) or frozenset(inputs) != expected_inputs:
            raise error_type()
    return graph


def _manifest_mutable_inputs() -> dict[str, object]:
    return {
        name: ([list(slot) for slot in slots] if len(slots) > 1 else list(slots[0]))
        for name, slots in _MUTABLE_SLOTS.items()
    }


class T2VWorkflowCompiler:
    """Compile only the repository's fixed, digest-pinned H3 T2V graph."""

    __slots__ = (
        "_available_node_types",
        "_callback_port",
        "_model_variant",
        "_template_prompt",
    )

    def __init__(
        self,
        *,
        template_path: Path = DEFAULT_TEMPLATE_PATH,
        available_node_types: Collection[str] | None = None,
        callback_port: int = DEFAULT_CALLBACK_PORT,
        model_variant: T2VModelVariant = T2VModelVariant.INT8_CONVROT,
    ) -> None:
        if isinstance(callback_port, bool) or not isinstance(callback_port, int):
            raise ValueError("callback port is invalid")
        if not 1 <= callback_port <= 65535:
            raise ValueError("callback port is invalid")
        self._callback_port = callback_port
        if not isinstance(model_variant, T2VModelVariant):
            raise ValueError("model variant is invalid")
        self._model_variant = model_variant
        self._available_node_types = self._normalize_node_types(available_node_types)
        document = self._load_template(Path(template_path))
        self._template_prompt = self._validate_template(document)

    @property
    def template_id(self) -> str:
        return TEMPLATE_ID

    @property
    def required_node_types(self) -> frozenset[str]:
        return REQUIRED_NODE_TYPES

    @property
    def callback_port(self) -> int:
        return self._callback_port

    @property
    def model_variant(self) -> T2VModelVariant:
        return self._model_variant

    @staticmethod
    def _normalize_node_types(
        values: Collection[str] | None,
    ) -> frozenset[str] | None:
        if values is None:
            return None
        if isinstance(values, (str, bytes)) or len(values) > 4096:
            raise ValueError("available node types are invalid")
        normalized = frozenset(values)
        if any(
            not isinstance(value, str) or _NODE_TYPE_PATTERN.fullmatch(value) is None
            for value in normalized
        ):
            raise ValueError("available node types are invalid")
        return normalized

    @staticmethod
    def _load_template(path: Path) -> dict[str, Any]:
        try:
            raw = path.read_bytes()
        except OSError:
            raise TemplateIntegrityError() from None
        if not 1 <= len(raw) <= MAX_TEMPLATE_BYTES:
            raise TemplateIntegrityError()
        if not secrets.compare_digest(hashlib.sha256(raw).hexdigest(), TEMPLATE_SHA256):
            raise TemplateIntegrityError()
        try:
            document = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
        except TemplateIntegrityError:
            raise
        except (UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            raise TemplateIntegrityError() from None
        if not isinstance(document, dict):
            raise TemplateIntegrityError()
        return document

    @staticmethod
    def _validate_template(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if set(document) != {"manifest", "prompt"}:
            raise TemplateIntegrityError()
        manifest = document.get("manifest")
        if not isinstance(manifest, dict) or set(manifest) != {
            "schema_version",
            "template_id",
            "mode",
            "format",
            "runtime_status",
            "official_source",
            "fixed_models",
            "callback",
            "mutable_inputs",
            "required_private_nodes",
            "forbidden_capabilities",
        }:
            raise TemplateIntegrityError()
        if (
            manifest.get("schema_version") != TEMPLATE_SCHEMA_VERSION
            or manifest.get("template_id") != TEMPLATE_ID
            or manifest.get("mode") != "t2v"
            or manifest.get("format") != "comfyui_api_prompt"
            or manifest.get("runtime_status") != "requires_private_nodes"
            or manifest.get("mutable_inputs") != _manifest_mutable_inputs()
        ):
            raise TemplateIntegrityError()
        source = manifest.get("official_source")
        if source != {
            "url": OFFICIAL_TEMPLATE_URL,
            "etag": OFFICIAL_TEMPLATE_ETAG,
            "content_length": 42197,
            "sha256": OFFICIAL_TEMPLATE_SHA256,
            "note": (
                "Converted from the official UI/subgraph workflow to API prompt "
                "format; outer SaveVideo is not included."
            ),
        }:
            raise TemplateIntegrityError()
        callback = manifest.get("callback")
        if callback != {
            "host": DEFAULT_CALLBACK_HOST,
            "default_port": DEFAULT_CALLBACK_PORT,
            "client_configurable": False,
        }:
            raise TemplateIntegrityError()
        if manifest.get("fixed_models") != {
            "diffusion": DIFFUSION_MODEL,
            "text_encoder": TEXT_ENCODER_MODEL,
            "video_vae": VIDEO_VAE_MODEL,
            "audio_vae": AUDIO_VAE_MODEL,
        }:
            raise TemplateIntegrityError()
        if manifest.get("required_private_nodes") != {
            "PrivateProgressBridge": "runtime_required",
            "PrivateVideoStreamOutput": "runtime_required",
        }:
            raise TemplateIntegrityError()
        if manifest.get("forbidden_capabilities") != list(_FORBIDDEN_CAPABILITIES):
            raise TemplateIntegrityError()

        graph = _as_node_graph(document.get("prompt"), template=True)
        for name, slots in _MUTABLE_SLOTS.items():
            for node_id, input_name in slots:
                if graph[node_id]["inputs"].get(input_name) != _PLACEHOLDERS[name]:
                    raise TemplateIntegrityError()
        for node_id, expected_inputs in _STATIC_INPUTS.items():
            inputs = graph[node_id]["inputs"]
            actual = {
                input_name: value
                for input_name, value in inputs.items()
                if (node_id, input_name) not in _MUTABLE_SLOT_SET
            }
            if actual != expected_inputs:
                raise TemplateIntegrityError()
        if any(
            node["class_type"] in FORBIDDEN_NODE_TYPES for node in graph.values()
        ):
            raise TemplateIntegrityError()
        T2VWorkflowCompiler._validate_static_links(graph, TemplateIntegrityError)
        return copy.deepcopy(graph)

    @staticmethod
    def _validate_static_links(
        graph: dict[str, dict[str, Any]],
        error_type: type[WorkflowCompilerError],
    ) -> None:
        for node_id, node in graph.items():
            for input_name, value in node["inputs"].items():
                if (node_id, input_name) in _MUTABLE_SLOT_SET:
                    continue
                if isinstance(value, list):
                    if (
                        len(value) != 2
                        or not isinstance(value[0], str)
                        or value[0] not in graph
                        or isinstance(value[1], bool)
                        or not isinstance(value[1], int)
                        or value[1] < 0
                    ):
                        raise error_type()

    def assert_worker_compatible(
        self,
        available_node_types: Collection[str] | None = None,
    ) -> None:
        normalized = self._normalize_node_types(available_node_types)
        active = self._available_node_types if normalized is None else normalized
        if active is None:
            raise WorkflowNotReadyError(REQUIRED_NODE_TYPES)
        missing = REQUIRED_NODE_TYPES.difference(active)
        if missing:
            raise WorkflowNotReadyError(missing)

    def compile(
        self,
        parameters: T2VWorkflowParameters,
        *,
        callback_token: PrivateCallbackToken,
        available_node_types: Collection[str] | None = None,
    ) -> CompiledWorkflow:
        """Compile a validated graph after proving Worker node compatibility."""

        if not isinstance(parameters, T2VWorkflowParameters):
            raise InvalidWorkflowParameters()
        if not isinstance(callback_token, PrivateCallbackToken):
            raise InvalidWorkflowParameters()
        self.assert_worker_compatible(available_node_types)

        graph = copy.deepcopy(self._template_prompt)
        # The variant is selected by trusted process configuration.  It is not
        # part of the public request surface and remains constrained to two
        # reviewed filenames from the same pinned model revision.
        graph["6"]["inputs"]["unet_name"] = self._model_variant.filename
        values: dict[str, object] = {
            "prompt": parameters.prompt,
            "width": parameters.width,
            "height": parameters.height,
            "frame_count": parameters.frame_count,
            "seed": parameters.seed,
            "steps": parameters.steps,
            "audio": parameters.audio,
            "private_callback_token": callback_token.get_secret_value(),
        }
        for name, slots in _MUTABLE_SLOTS.items():
            for node_id, input_name in slots:
                graph[node_id]["inputs"][input_name] = values[name]

        self._validate_compiled(graph, parameters, callback_token)
        serialized = json.dumps(
            graph,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return CompiledWorkflow(
            template_id=TEMPLATE_ID,
            frame_count=parameters.frame_count,
            callback_host=DEFAULT_CALLBACK_HOST,
            callback_port=self._callback_port,
            _prompt_json=serialized,
        )

    def _validate_compiled(
        self,
        graph: dict[str, dict[str, Any]],
        parameters: T2VWorkflowParameters,
        callback_token: PrivateCallbackToken,
    ) -> None:
        graph = _as_node_graph(graph, template=False)
        expected_dynamic: dict[tuple[str, str], object] = {}
        values: dict[str, object] = {
            "prompt": parameters.prompt,
            "width": parameters.width,
            "height": parameters.height,
            "frame_count": parameters.frame_count,
            "seed": parameters.seed,
            "steps": parameters.steps,
            "audio": parameters.audio,
            "private_callback_token": callback_token.get_secret_value(),
        }
        for name, slots in _MUTABLE_SLOTS.items():
            for slot in slots:
                expected_dynamic[slot] = values[name]

        for node_id, node in graph.items():
            if node["class_type"] in FORBIDDEN_NODE_TYPES:
                raise CompiledWorkflowValidationError()
            template_inputs = self._template_prompt[node_id]["inputs"]
            for input_name, value in node["inputs"].items():
                slot = (node_id, input_name)
                expected = expected_dynamic.get(slot, template_inputs[input_name])
                if slot == ("6", "unet_name"):
                    expected = self._model_variant.filename
                if type(value) is not type(expected) or value != expected:
                    raise CompiledWorkflowValidationError()
        self._validate_static_links(graph, CompiledWorkflowValidationError)


__all__ = [
    "ALLOWED_NODE_TYPES",
    "AUDIO_VAE_MODEL",
    "CompiledWorkflow",
    "CompiledWorkflowValidationError",
    "DEFAULT_CALLBACK_HOST",
    "DEFAULT_CALLBACK_PORT",
    "DEFAULT_TEMPLATE_PATH",
    "DIFFUSION_MODEL",
    "FORBIDDEN_NODE_TYPES",
    "FP8_DIFFUSION_MODEL",
    "InvalidWorkflowParameters",
    "OFFICIAL_TEMPLATE_ETAG",
    "OFFICIAL_TEMPLATE_SHA256",
    "OFFICIAL_TEMPLATE_URL",
    "PrivateCallbackToken",
    "REQUIRED_NODE_TYPES",
    "REQUIRED_PRIVATE_NODE_TYPES",
    "T2VWorkflowCompiler",
    "T2VModelVariant",
    "T2VWorkflowParameters",
    "TEMPLATE_ID",
    "TEMPLATE_SHA256",
    "TEXT_ENCODER_MODEL",
    "TemplateIntegrityError",
    "VIDEO_VAE_MODEL",
    "WorkflowCompilerError",
    "WorkflowNotReadyError",
    "frame_count_for_duration",
]
