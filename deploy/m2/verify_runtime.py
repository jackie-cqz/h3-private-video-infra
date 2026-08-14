#!/usr/bin/env python3
"""Fail-closed verification for the pinned single-card M2 runtime.

The verifier emits only stable result codes.  It never downloads artifacts and
never prints local paths, model contents, prompts, hashes observed at runtime,
or exception details.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn


class VerificationFailure(RuntimeError):
    __slots__ = ("code",)

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _fail(code: str) -> NoReturn:
    raise VerificationFailure(code)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb", buffering=1024 * 1024) as stream:
            while chunk := stream.read(8 * 1024 * 1024):
                digest.update(chunk)
    except OSError:
        _fail("ARTIFACT_UNREADABLE")
    return digest.hexdigest()


def _regular_file_beneath(path: Path, root: Path) -> Path:
    try:
        resolved_root = root.resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        _fail("ARTIFACT_BOUNDARY_INVALID")
    if path.is_symlink() or not resolved.is_file():
        _fail("ARTIFACT_TYPE_INVALID")
    return resolved


def _load_lock(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        if not 1 <= len(raw) <= 128 * 1024:
            _fail("LOCK_SIZE_INVALID")
        value = json.loads(raw)
    except VerificationFailure:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        _fail("LOCK_INVALID")
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        _fail("LOCK_INVALID")
    return value


def _require_text(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        _fail("LOCK_INVALID")
    return value


def _verify_source_tree(lock: dict[str, Any], repo_root: Path, runtime_root: Path) -> None:
    workflow = lock.get("workflow")
    comfy = lock.get("comfyui")
    private_runtime = lock.get("private_runtime")
    if (
        not isinstance(workflow, dict)
        or not isinstance(comfy, dict)
        or not isinstance(private_runtime, dict)
    ):
        _fail("LOCK_INVALID")
    template = _regular_file_beneath(
        repo_root / _require_text(workflow, "private_template"), repo_root
    )
    if _sha256(template) != _require_text(workflow, "private_template_sha256"):
        _fail("WORKFLOW_DIGEST_MISMATCH")
    i2v_template_name = workflow.get("private_i2v_template")
    i2v_template_digest = workflow.get("private_i2v_template_sha256")
    if not isinstance(i2v_template_name, str) or not isinstance(
        i2v_template_digest, str
    ):
        _fail("LOCK_INVALID")
    i2v_template = _regular_file_beneath(repo_root / i2v_template_name, repo_root)
    if _sha256(i2v_template) != i2v_template_digest:
        _fail("WORKFLOW_DIGEST_MISMATCH")
    requirements = _regular_file_beneath(
        runtime_root / "ComfyUI" / "requirements.txt", runtime_root
    )
    if _sha256(requirements) != _require_text(comfy, "requirements_sha256"):
        _fail("COMFY_REQUIREMENTS_MISMATCH")
    patch = comfy.get("patch")
    if not isinstance(patch, dict):
        _fail("LOCK_INVALID")
    patch_file = _regular_file_beneath(
        repo_root / _require_text(patch, "path"), repo_root
    )
    if _sha256(patch_file) != _require_text(patch, "sha256"):
        _fail("COMFY_PATCH_DIGEST_MISMATCH")
    patched_files = patch.get("files")
    if not isinstance(patched_files, list) or len(patched_files) != 3:
        _fail("LOCK_INVALID")
    expected_dirty: set[str] = set()
    for patched in patched_files:
        if not isinstance(patched, dict):
            _fail("LOCK_INVALID")
        relative = _require_text(patched, "path")
        if relative in expected_dirty or relative.startswith("/") or ".." in Path(relative).parts:
            _fail("LOCK_INVALID")
        expected_dirty.add(relative)
        source = _regular_file_beneath(runtime_root / "ComfyUI" / relative, runtime_root)
        if _sha256(source) != _require_text(patched, "sha256"):
            _fail("COMFY_PATCH_NOT_APPLIED")
    artifacts = private_runtime.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 5:
        _fail("LOCK_INVALID")
    seen: set[str] = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            _fail("LOCK_INVALID")
        relative = _require_text(artifact, "path")
        if relative in seen or relative.startswith("/") or ".." in Path(relative).parts:
            _fail("LOCK_INVALID")
        seen.add(relative)
        source = _regular_file_beneath(repo_root / relative, repo_root)
        if _sha256(source) != _require_text(artifact, "sha256"):
            _fail("PRIVATE_RUNTIME_DIGEST_MISMATCH")
    # The launcher copies only these digest-verified files to a fresh tmpfs
    # custom-node tree.  No unlisted repository sibling is on ComfyUI's
    # executable custom-node path.
    try:
        result = subprocess.run(
            ("git", "-C", str(runtime_root / "ComfyUI"), "rev-parse", "HEAD"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        _fail("COMFY_REVISION_UNAVAILABLE")
    if result.returncode != 0 or result.stdout.strip() != _require_text(comfy, "commit"):
        _fail("COMFY_REVISION_MISMATCH")
    try:
        dirty = subprocess.run(
            (
                "git",
                "-C",
                str(runtime_root / "ComfyUI"),
                "status",
                "--porcelain",
                "--untracked-files=all",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        _fail("COMFY_REVISION_UNAVAILABLE")
    actual_dirty = {
        line[3:]
        for line in dirty.stdout.splitlines()
        if len(line) >= 4
    }
    if dirty.returncode != 0 or actual_dirty != expected_dirty:
        _fail("COMFY_SOURCE_DIRTY")


def _verify_packages(lock: dict[str, Any], profile_name: str) -> None:
    profiles = lock.get("profiles")
    packages = lock.get("packages")
    if not isinstance(profiles, dict) or not isinstance(packages, dict):
        _fail("LOCK_INVALID")
    profile = profiles.get(profile_name)
    if not isinstance(profile, dict):
        _fail("PROFILE_INVALID")
    if platform.python_version() != _require_text(lock, "python"):
        _fail("PYTHON_VERSION_MISMATCH")
    expected = {
        "torch": _require_text(profile, "torch"),
        "torchvision": _require_text(profile, "torchvision"),
        "torchaudio": _require_text(profile, "torchaudio"),
        "comfy-kitchen": _require_text(packages, "comfy-kitchen"),
        "comfy-aimdo": _require_text(packages, "comfy-aimdo"),
        "comfyui-workflow-templates": _require_text(
            packages, "comfyui-workflow-templates"
        ),
        "comfyui-frontend-package": _require_text(
            packages, "comfyui-frontend-package"
        ),
        "comfyui-embedded-docs": _require_text(packages, "comfyui-embedded-docs"),
    }
    try:
        actual = {name: importlib.metadata.version(name) for name in expected}
    except importlib.metadata.PackageNotFoundError:
        _fail("PACKAGE_MISSING")
    if actual != expected:
        _fail("PACKAGE_VERSION_MISMATCH")
    try:
        import torch
    except Exception:
        _fail("TORCH_IMPORT_FAILED")
    if torch.version.cuda != _require_text(profile, "cuda_runtime"):
        _fail("CUDA_RUNTIME_MISMATCH")
    try:
        if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
            _fail("CUDA_DEVICE_BOUNDARY_INVALID")
        if "A100" not in torch.cuda.get_device_name(0):
            _fail("GPU_MODEL_MISMATCH")
    except VerificationFailure:
        raise
    except Exception:
        _fail("CUDA_PROBE_FAILED")


def _verify_models(
    lock: dict[str, Any], profile_name: str, model_root: Path
) -> None:
    models = lock.get("models")
    if not isinstance(models, list):
        _fail("LOCK_INVALID")
    selected = []
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("profiles"), list):
            _fail("LOCK_INVALID")
        if profile_name in model["profiles"]:
            selected.append(model)
    if len(selected) != 4:
        _fail("PROFILE_MODEL_SET_INVALID")
    for model in selected:
        relative = _require_text(model, "path")
        size = model.get("size_bytes")
        expected_digest = _require_text(model, "sha256")
        if (
            relative.startswith("/")
            or ".." in Path(relative).parts
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size <= 0
        ):
            _fail("LOCK_INVALID")
        artifact = _regular_file_beneath(model_root / relative, model_root)
        try:
            if artifact.stat().st_size != size:
                _fail("MODEL_SIZE_MISMATCH")
        except OSError:
            _fail("ARTIFACT_UNREADABLE")
        if _sha256(artifact) != expected_digest:
            _fail("MODEL_DIGEST_MISMATCH")


def _verify_ffmpeg(lock: dict[str, Any]) -> None:
    media = lock.get("media")
    if not isinstance(media, dict):
        _fail("LOCK_INVALID")
    expected = _require_text(media, "ffmpeg")
    try:
        result = subprocess.run(
            ("ffmpeg", "-version"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        _fail("FFMPEG_UNAVAILABLE")
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    if result.returncode != 0 or not first_line.startswith(f"ffmpeg version {expected} "):
        _fail("FFMPEG_VERSION_MISMATCH")


def verify(profile: str, repo_root: Path, runtime_root: Path) -> None:
    lock = _load_lock(repo_root / "deploy" / "m2" / "runtime.lock.json")
    if profile not in {"production_int8", "compatibility_fp8"}:
        _fail("PROFILE_INVALID")
    _verify_source_tree(lock, repo_root, runtime_root)
    _verify_packages(lock, profile)
    _verify_models(lock, profile, runtime_root / "ComfyUI" / "models")
    _verify_ffmpeg(lock)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    try:
        arguments = parser.parse_args()
        verify(arguments.profile, arguments.repo_root, arguments.runtime_root)
    except VerificationFailure as exc:
        print(f"M2_RUNTIME_CHECK_FAILED {exc.code}", file=sys.stderr)
        return 78
    except (SystemExit, Exception):
        print("M2_RUNTIME_CHECK_FAILED INTERNAL_CHECK_ERROR", file=sys.stderr)
        return 78
    print(f"M2_RUNTIME_OK profile={arguments.profile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
