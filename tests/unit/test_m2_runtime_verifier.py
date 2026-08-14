from __future__ import annotations

import hashlib
import importlib.util
import json
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


_MODULE_PATH = Path(__file__).parents[2] / "deploy" / "m2" / "verify_runtime.py"
_SPEC = importlib.util.spec_from_file_location("h3_m2_runtime_verifier", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verifier)


def test_distribution_includes_collision_free_worker_runtime() -> None:
    project_root = Path(__file__).parents[2]
    with (project_root / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)

    includes = project["tool"]["setuptools"]["packages"]["find"]["include"]

    assert "app*" in includes
    assert "h3_private_runtime*" in includes


def test_launcher_uses_fresh_tmpfs_import_and_custom_node_stage() -> None:
    project_root = Path(__file__).parents[2]
    launcher = (project_root / "deploy" / "m2" / "start_worker.sh").read_text()

    assert 'mktemp -d "${H3_WORKER_RAM_ROOT}/stage.XXXXXX"' in launcher
    assert '--base-directory "${H3_WORKER_BASE}"' in launcher
    assert 'export PYTHONPATH="${H3_WORKER_IMPORT_ROOT}"' in launcher
    assert "export PYTHONDONTWRITEBYTECODE=1" in launcher
    assert 'export PYTHONPATH="${H3_M2_REPO_ROOT}"' not in launcher
    assert 'H3_M2_PROFILE="${H3_M2_PROFILE:-compatibility_fp8}"' in launcher


def test_reviewed_comfy_patch_defines_post_cleanup_terminal_barrier() -> None:
    project_root = Path(__file__).parents[2]
    patch = (
        project_root / "deploy" / "m2" / "patches" / "comfyui-zero-persistence.patch"
    ).read_text()

    assert "self.history_result = {}" in patch
    assert "status_str='h3_private_cleaning'" in patch
    assert "Publish terminal history only after all sensitive references" in patch
    assert "H3_PRIVATE_EXECUTION_FAILED" in patch
    assert "H3_PRIVATE_GPU_OOM" in patch
    assert "shift_model not in current_loaded_models" in patch
    assert "current_loaded_models.remove(shift_model)" in patch


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _fixture_tree(tmp_path: Path) -> tuple[Path, Path, dict[str, object]]:
    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    workflow = repo / "workflows" / "h3.json"
    requirements = runtime / "ComfyUI" / "requirements.txt"
    workflow.parent.mkdir(parents=True)
    requirements.parent.mkdir(parents=True)
    workflow.write_bytes(b"reviewed workflow")
    i2v_workflow = repo / "workflows" / "h3-i2v.json"
    i2v_workflow.write_bytes(b"reviewed i2v workflow")
    requirements.write_bytes(b"fixed requirements")
    patch_file = repo / "deploy" / "m2" / "privacy.patch"
    patch_file.parent.mkdir(parents=True)
    patch_file.write_bytes(b"reviewed patch")
    private_artifacts: list[dict[str, str]] = []
    for relative in (
        "custom_nodes/h3_private_nodes/__init__.py",
        "custom_nodes/h3_private_nodes/nodes.py",
        "custom_nodes/h3_private_nodes/README.md",
        "private_runtime/__init__.py",
        "private_runtime/encoder.py",
    ):
        artifact = repo / relative
        artifact.parent.mkdir(parents=True, exist_ok=True)
        payload = relative.encode()
        artifact.write_bytes(payload)
        private_artifacts.append({"path": relative, "sha256": _digest(payload)})
    patched_files: list[dict[str, str]] = []
    for relative in ("comfy/model_management.py", "execution.py", "main.py"):
        artifact = runtime / "ComfyUI" / relative
        artifact.parent.mkdir(parents=True, exist_ok=True)
        payload = f"patched {relative}".encode()
        artifact.write_bytes(payload)
        patched_files.append({"path": relative, "sha256": _digest(payload)})
    lock: dict[str, object] = {
        "schema_version": 1,
        "python": "3.13.11",
        "comfyui": {
            "commit": "a" * 40,
            "requirements_sha256": _digest(b"fixed requirements"),
            "patch": {
                "path": "deploy/m2/privacy.patch",
                "sha256": _digest(b"reviewed patch"),
                "files": patched_files,
            },
        },
        "workflow": {
            "private_template": "workflows/h3.json",
            "private_template_sha256": _digest(b"reviewed workflow"),
            "private_i2v_template": "workflows/h3-i2v.json",
            "private_i2v_template_sha256": _digest(b"reviewed i2v workflow"),
        },
        "private_runtime": {"artifacts": private_artifacts},
        "profiles": {
            "compatibility_fp8": {
                "torch": "2.10.0+cu126",
                "torchvision": "0.25.0+cu126",
                "torchaudio": "2.10.0+cu126",
                "cuda_runtime": "12.6",
            }
        },
        "packages": {
            "comfy-kitchen": "0.2.30",
            "comfy-aimdo": "0.4.13",
            "comfyui-workflow-templates": "0.11.39",
            "comfyui-frontend-package": "1.48.7",
            "comfyui-embedded-docs": "0.5.9",
        },
        "models": [],
        "media": {"ffmpeg": "4.2.7-0ubuntu0.1"},
    }
    return repo, runtime, lock


def _pinned_source_probe(args: object, **_kwargs: object) -> SimpleNamespace:
    command = tuple(args) if isinstance(args, (tuple, list)) else ()
    if "rev-parse" in command:
        return SimpleNamespace(returncode=0, stdout="a" * 40 + "\n")
    if "status" in command:
        return SimpleNamespace(
            returncode=0,
            stdout=" M comfy/model_management.py\n M execution.py\n M main.py\n",
        )
    raise AssertionError("unexpected source probe")


def test_source_tree_accepts_exact_digests_and_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, runtime, lock = _fixture_tree(tmp_path)
    monkeypatch.setattr(verifier.subprocess, "run", _pinned_source_probe)

    verifier._verify_source_tree(lock, repo, runtime)


def test_source_tree_rejects_workflow_digest_without_echoing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, runtime, lock = _fixture_tree(tmp_path)
    workflow = lock["workflow"]
    assert isinstance(workflow, dict)
    workflow["private_template_sha256"] = "0" * 64
    monkeypatch.setattr(verifier.subprocess, "run", _pinned_source_probe)

    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._verify_source_tree(lock, repo, runtime)

    assert caught.value.code == "WORKFLOW_DIGEST_MISMATCH"
    assert str(repo) not in str(caught.value)


def test_regular_file_boundary_rejects_symlink(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "sensitive-model"
    outside.write_bytes(b"secret")
    link = root / "model.safetensors"
    link.symlink_to(outside)

    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._regular_file_beneath(link, root)

    assert caught.value.code == "ARTIFACT_BOUNDARY_INVALID"
    assert str(outside) not in str(caught.value)


def test_model_profile_verifies_exact_set_size_and_hash(tmp_path: Path) -> None:
    model_root = tmp_path / "models"
    model_root.mkdir()
    models: list[dict[str, object]] = []
    for index in range(4):
        payload = f"model-{index}".encode()
        relative = f"group/model-{index}.bin"
        artifact = model_root / relative
        artifact.parent.mkdir(exist_ok=True)
        artifact.write_bytes(payload)
        models.append(
            {
                "path": relative,
                "size_bytes": len(payload),
                "sha256": _digest(payload),
                "profiles": ["compatibility_fp8"],
            }
        )
    lock = {"models": models}

    verifier._verify_models(lock, "compatibility_fp8", model_root)

    models[2]["size_bytes"] = 1
    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._verify_models(lock, "compatibility_fp8", model_root)
    assert caught.value.code == "MODEL_SIZE_MISMATCH"


def test_model_profile_rejects_path_traversal_before_read(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    models = [
        {
            "path": "../outside",
            "size_bytes": 1,
            "sha256": "0" * 64,
            "profiles": ["compatibility_fp8"],
        }
        for _ in range(4)
    ]

    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._verify_models(
            {"models": models}, "compatibility_fp8", root
        )
    assert caught.value.code == "LOCK_INVALID"


def test_load_lock_rejects_oversized_or_malformed_document(tmp_path: Path) -> None:
    lock = tmp_path / "runtime.lock.json"
    lock.write_bytes(b"x" * (128 * 1024 + 1))
    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._load_lock(lock)
    assert caught.value.code == "LOCK_SIZE_INVALID"

    lock.write_text(json.dumps({"schema_version": 2}))
    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._load_lock(lock)
    assert caught.value.code == "LOCK_INVALID"


def test_package_probe_rejects_version_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _runtime, lock = _fixture_tree(tmp_path)
    monkeypatch.setattr(verifier.platform, "python_version", lambda: "3.13.11")

    def version(name: str) -> str:
        if name == "torch":
            return "unreviewed"
        expected = {
            "torchvision": "0.25.0+cu126",
            "torchaudio": "2.10.0+cu126",
            "comfy-kitchen": "0.2.30",
            "comfy-aimdo": "0.4.13",
            "comfyui-workflow-templates": "0.11.39",
            "comfyui-frontend-package": "1.48.7",
            "comfyui-embedded-docs": "0.5.9",
        }
        return expected[name]

    monkeypatch.setattr(verifier.importlib.metadata, "version", version)
    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._verify_packages(lock, "compatibility_fp8")
    assert caught.value.code == "PACKAGE_VERSION_MISMATCH"


def test_cuda_probe_requires_exactly_one_visible_a100(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, _runtime, lock = _fixture_tree(tmp_path)
    monkeypatch.setattr(verifier.platform, "python_version", lambda: "3.13.11")
    versions = {
        "torch": "2.10.0+cu126",
        "torchvision": "0.25.0+cu126",
        "torchaudio": "2.10.0+cu126",
        "comfy-kitchen": "0.2.30",
        "comfy-aimdo": "0.4.13",
        "comfyui-workflow-templates": "0.11.39",
        "comfyui-frontend-package": "1.48.7",
        "comfyui-embedded-docs": "0.5.9",
    }
    monkeypatch.setattr(
        verifier.importlib.metadata, "version", lambda name: versions[name]
    )
    fake_torch = ModuleType("torch")
    fake_torch.version = SimpleNamespace(cuda="12.6")
    fake_torch.cuda = SimpleNamespace(
        is_available=lambda: True,
        device_count=lambda: 2,
        get_device_name=lambda _index: "NVIDIA A100-SXM4-40GB",
    )
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    with pytest.raises(verifier.VerificationFailure) as caught:
        verifier._verify_packages(lock, "compatibility_fp8")
    assert caught.value.code == "CUDA_DEVICE_BOUNDARY_INVALID"
