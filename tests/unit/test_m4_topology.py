from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "deploy" / "m4" / "worker_topology.py"
START_SCRIPT = ROOT / "deploy" / "m4" / "start_workers.sh"
WORKER_SCRIPT = ROOT / "deploy" / "m2" / "start_worker.sh"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m4_worker_topology", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_m4_topology_is_exactly_four_contiguous_loopback_workers() -> None:
    module = _module()
    assert module.WORKER_COUNT == 4
    assert module.BASE_PORT == 8188
    assert module.REQUIRED_PRIVATE_NODES == {
        "PrivateMemoryAssetLoad",
        "PrivateProgressBridge",
        "PrivateVideoStreamOutput",
    }

    source = START_SCRIPT.read_text()
    assert "for H3_M4_SLOT in 0 1 2 3" in source
    assert 'H3_WORKER_GPU="${H3_M4_SLOT}"' in source
    assert 'H3_WORKER_PORT="$((8188 + H3_M4_SLOT))"' in source
    assert 'H3_WORKER_RAM_ROOT="/dev/shm/h3-private-worker${H3_M4_SLOT}"' in source
    assert "restart_slot" in source
    assert "scrub-slot --slot" in source
    assert 'echo "M4_WORKER_EXITED"' not in source
    assert "--listen 0.0.0.0" not in source
    worker_source = WORKER_SCRIPT.read_text()
    assert '--cuda-device "${H3_WORKER_GPU}"' in worker_source
    assert "--cuda-device 0" not in worker_source


def test_host_validation_requires_gpu_indices_zero_through_three(monkeypatch) -> None:
    module = _module()

    class Result:
        returncode = 0
        stdout = "0\n1\n2\n3\n"

    monkeypatch.setattr(module.subprocess, "run", lambda *_a, **_kw: Result())
    module._validate_host()

    Result.stdout = "0\n1\n3\n"
    with pytest.raises(module.TopologyError, match="M4_GPU_TOPOLOGY_INVALID"):
        module._validate_host()


def test_wait_ready_rejects_duplicate_or_missing_worker_processes() -> None:
    module = _module()
    with pytest.raises(module.TopologyError, match="M4_PROCESS_TOPOLOGY_INVALID"):
        module._wait_ready((1, 2, 3), 0)
    with pytest.raises(module.TopologyError, match="M4_PROCESS_TOPOLOGY_INVALID"):
        module._wait_ready((1, 1, 2, 3), 0)


def test_runtime_binding_requires_each_pid_on_its_physical_gpu(monkeypatch) -> None:
    module = _module()

    class Result:
        returncode = 0

        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    outputs = iter(
        (
            Result("0, GPU-A\n1, GPU-B\n2, GPU-C\n3, GPU-D\n"),
            Result("100, GPU-A\n101, GPU-B\n102, GPU-C\n103, GPU-D\n"),
        )
    )
    monkeypatch.setattr(module.subprocess, "run", lambda *_a, **_kw: next(outputs))
    assert module._runtime_gpu_binding((100, 101, 102, 103), (0, 1, 2, 3))

    outputs = iter(
        (
            Result("0, GPU-A\n1, GPU-B\n2, GPU-C\n3, GPU-D\n"),
            Result("100, GPU-A\n101, GPU-A\n102, GPU-A\n103, GPU-A\n"),
        )
    )
    assert not module._runtime_gpu_binding((100, 101, 102, 103), (0, 1, 2, 3))


def test_recovered_slot_requires_same_pid_binding_and_live_endpoint(monkeypatch) -> None:
    module = _module()
    monkeypatch.setattr(module.os, "kill", lambda _pid, _signal: None)
    monkeypatch.setattr(module, "_probe", lambda port: port == 8190)
    monkeypatch.setattr(
        module,
        "_process_binding",
        lambda pid, slot: pid == 4321 and slot == 2,
    )
    monkeypatch.setattr(
        module,
        "_runtime_gpu_binding",
        lambda pids, slots: pids == (4321,) and slots == (2,),
    )

    module._wait_slot(4321, 2, 0.1)
    with pytest.raises(module.TopologyError, match="M4_PROCESS_TOPOLOGY_INVALID"):
        module._wait_slot(4321, 4, 0.1)


def test_stopped_worker_scrub_is_bounded_to_reviewed_tmpfs_tree(
    monkeypatch,
    tmp_path,
) -> None:
    module = _module()
    root = tmp_path / "worker0"
    for name in ("input", "output", "temp", "user"):
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "content.bin").write_bytes(b"private-canary")
    stage = root / "stage.abcdef"
    stage.mkdir()
    (stage / "runtime.py").write_text("reviewed")
    monkeypatch.setattr(module, "_worker_ram_root", lambda _slot: root)
    monkeypatch.setattr(module, "_is_expected_ram_location", lambda _path, _slot: True)
    monkeypatch.setattr(module, "_tmpfs_mount", lambda _path: ("tmpfs", "/dev/shm"))

    module._scrub_slot(0)

    assert not stage.exists()
    assert all(not any((root / name).iterdir()) for name in ("input", "output", "temp", "user"))


def test_worker_scrub_rejects_unknown_root_entries_before_deleting(
    monkeypatch,
    tmp_path,
) -> None:
    module = _module()
    root = tmp_path / "worker0"
    root.mkdir()
    unknown = root / "unmanaged"
    unknown.write_bytes(b"do-not-follow")
    monkeypatch.setattr(module, "_worker_ram_root", lambda _slot: root)
    monkeypatch.setattr(module, "_is_expected_ram_location", lambda _path, _slot: True)
    monkeypatch.setattr(module, "_tmpfs_mount", lambda _path: ("tmpfs", "/dev/shm"))

    with pytest.raises(module.TopologyError, match="M4_WORKER_RAM_SCRUB_FAILED"):
        module._scrub_slot(0)
    assert unknown.read_bytes() == b"do-not-follow"
