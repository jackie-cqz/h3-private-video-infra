#!/usr/bin/env python3
"""Validate and probe the fixed four-worker M4 topology without content I/O."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import time
import urllib.request
from pathlib import Path


WORKER_COUNT = 4
BASE_PORT = 8188
REQUIRED_PRIVATE_NODES = frozenset(
    {"PrivateMemoryAssetLoad", "PrivateProgressBridge", "PrivateVideoStreamOutput"}
)


class TopologyError(RuntimeError):
    pass


def _validate_host() -> None:
    try:
        result = subprocess.run(
            (
                "nvidia-smi",
                "--query-gpu=index",
                "--format=csv,noheader,nounits",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise TopologyError("M4_GPU_TOPOLOGY_INVALID") from None
    indices = tuple(line.strip() for line in result.stdout.splitlines() if line.strip())
    if result.returncode != 0 or indices[:WORKER_COUNT] != ("0", "1", "2", "3"):
        raise TopologyError("M4_GPU_TOPOLOGY_INVALID")


def _probe(port: int) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/system_stats", timeout=2) as response:
            stats = json.load(response)
        with opener.open(f"http://127.0.0.1:{port}/object_info", timeout=2) as response:
            nodes = json.load(response)
    except Exception:
        return False
    devices = stats.get("devices") if isinstance(stats, dict) else None
    if not isinstance(devices, list) or len(devices) != 1:
        return False
    device = devices[0]
    if not isinstance(device, dict) or device.get("type") != "cuda":
        return False
    return isinstance(nodes, dict) and REQUIRED_PRIVATE_NODES <= nodes.keys()


def _process_binding(pid: int, slot: int) -> bool:
    try:
        environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    expected_port = str(BASE_PORT + slot).encode("ascii")
    expected_ram = f"/dev/shm/h3-private-worker{slot}".encode("ascii")
    pairs = list(zip(arguments, arguments[1:]))
    return (
        f"CUDA_VISIBLE_DEVICES={slot}".encode("ascii") in environment
        and (b"--listen", b"127.0.0.1") in pairs
        and (b"--port", expected_port) in pairs
        and (b"--cuda-device", str(slot).encode("ascii")) in pairs
        and (b"--input-directory", expected_ram + b"/input") in pairs
        and (b"--output-directory", expected_ram + b"/output") in pairs
        and (b"--temp-directory", expected_ram + b"/temp") in pairs
        and (b"--user-directory", expected_ram + b"/user") in pairs
    )


def _runtime_gpu_binding(pids: tuple[int, ...], slots: tuple[int, ...]) -> bool:
    """Verify the NVIDIA runtime maps every Worker PID to its physical slot."""

    if len(pids) != len(slots) or len(set(pids)) != len(pids):
        return False
    try:
        gpu_result = subprocess.run(
            (
                "nvidia-smi",
                "--query-gpu=index,uuid",
                "--format=csv,noheader,nounits",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
        process_result = subprocess.run(
            (
                "nvidia-smi",
                "--query-compute-apps=pid,gpu_uuid",
                "--format=csv,noheader,nounits",
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if gpu_result.returncode != 0 or process_result.returncode != 0:
        return False

    gpu_uuids: dict[int, str] = {}
    for line in gpu_result.stdout.splitlines():
        fields = tuple(field.strip() for field in line.split(","))
        if len(fields) != 2 or not fields[0].isdigit() or not fields[1]:
            return False
        gpu_uuids[int(fields[0], 10)] = fields[1]
    process_uuids: dict[int, str] = {}
    for line in process_result.stdout.splitlines():
        fields = tuple(field.strip() for field in line.split(","))
        if len(fields) != 2 or not fields[0].isdigit() or not fields[1]:
            return False
        process_uuids[int(fields[0], 10)] = fields[1]
    return all(
        gpu_uuids.get(slot) is not None
        and process_uuids.get(pid) == gpu_uuids[slot]
        for pid, slot in zip(pids, slots, strict=True)
    )


def _wait_ready(pids: tuple[int, ...], timeout_seconds: float) -> None:
    if len(pids) != WORKER_COUNT or len(set(pids)) != WORKER_COUNT:
        raise TopologyError("M4_PROCESS_TOPOLOGY_INVALID")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        for pid in pids:
            try:
                os.kill(pid, 0)
            except OSError:
                raise TopologyError("M4_WORKER_EXITED") from None
        if (
            all(_probe(BASE_PORT + slot) for slot in range(WORKER_COUNT))
            and all(_process_binding(pid, slot) for slot, pid in enumerate(pids))
            and _runtime_gpu_binding(pids, tuple(range(WORKER_COUNT)))
        ):
            return
        time.sleep(1)
    raise TopologyError("M4_WORKER_READINESS_TIMEOUT")


def _wait_slot(pid: int, slot: int, timeout_seconds: float) -> None:
    if slot not in range(WORKER_COUNT) or pid < 1:
        raise TopologyError("M4_PROCESS_TOPOLOGY_INVALID")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            raise TopologyError("M4_WORKER_EXITED") from None
        if (
            _probe(BASE_PORT + slot)
            and _process_binding(pid, slot)
            and _runtime_gpu_binding((pid,), (slot,))
        ):
            return
        time.sleep(1)
    raise TopologyError("M4_WORKER_READINESS_TIMEOUT")


def _worker_ram_root(slot: int) -> Path:
    return Path(f"/dev/shm/h3-private-worker{slot}")


def _is_expected_ram_location(path: Path, slot: int) -> bool:
    return path == Path(f"/dev/shm/h3-private-worker{slot}")


def _tmpfs_mount(path: Path) -> tuple[str, str] | None:
    try:
        result = subprocess.run(
            ("findmnt", "-n", "-o", "FSTYPE,TARGET", "-T", str(path)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = result.stdout.strip().split()
    if result.returncode != 0 or len(fields) != 2:
        return None
    return fields[0], fields[1]


def _scrub_slot(slot: int) -> None:
    """Remove only a stopped Worker's reviewed tmpfs content tree."""

    if slot not in range(WORKER_COUNT):
        raise TopologyError("M4_PROCESS_TOPOLOGY_INVALID")
    root = _worker_ram_root(slot)
    if not root.exists():
        return
    try:
        root_stat = root.lstat()
        resolved = root.resolve(strict=True)
    except OSError:
        raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED") from None
    mount = _tmpfs_mount(root)
    if (
        not stat.S_ISDIR(root_stat.st_mode)
        or stat.S_ISLNK(root_stat.st_mode)
        or resolved != root
        or not _is_expected_ram_location(resolved, slot)
        or mount is None
        or mount[0] != "tmpfs"
    ):
        raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED")

    fixed_names = {"input", "output", "temp", "user"}
    try:
        entries = tuple(root.iterdir())
        for entry in entries:
            entry_stat = entry.lstat()
            if entry.name in fixed_names:
                if not stat.S_ISDIR(entry_stat.st_mode) or stat.S_ISLNK(
                    entry_stat.st_mode
                ):
                    raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED")
                if _tmpfs_mount(entry) != mount:
                    raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED")
            elif not (
                entry.name.startswith("stage.")
                and stat.S_ISDIR(entry_stat.st_mode)
                and not stat.S_ISLNK(entry_stat.st_mode)
                and _tmpfs_mount(entry) == mount
            ):
                raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED")

        for entry in entries:
            if entry.name.startswith("stage."):
                shutil.rmtree(entry)
                continue
            for child in tuple(entry.iterdir()):
                child_stat = child.lstat()
                if stat.S_ISDIR(child_stat.st_mode) and not stat.S_ISLNK(
                    child_stat.st_mode
                ):
                    shutil.rmtree(child)
                else:
                    child.unlink()
    except TopologyError:
        raise
    except OSError:
        raise TopologyError("M4_WORKER_RAM_SCRUB_FAILED") from None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=("validate-host", "wait-ready", "wait-slot", "scrub-slot")
    )
    parser.add_argument("--pid", action="append", type=int, default=[])
    parser.add_argument("--slot", type=int)
    parser.add_argument("--timeout-seconds", type=float, default=900.0)
    args = parser.parse_args()
    try:
        if args.command == "validate-host":
            _validate_host()
            success = "M4_GPU_TOPOLOGY_OK indices=0-3"
        elif args.command == "wait-ready":
            _wait_ready(tuple(args.pid), args.timeout_seconds)
            success = "M4_WORKER_TOPOLOGY_OK count=4 ports=8188-8191"
        elif args.command == "wait-slot":
            if len(args.pid) != 1 or args.slot is None:
                raise TopologyError("M4_PROCESS_TOPOLOGY_INVALID")
            _wait_slot(args.pid[0], args.slot, args.timeout_seconds)
            success = f"M4_WORKER_RECOVERED slot={args.slot}"
        else:
            if args.pid or args.slot is None:
                raise TopologyError("M4_PROCESS_TOPOLOGY_INVALID")
            _scrub_slot(args.slot)
            success = f"M4_WORKER_RAM_SCRUBBED slot={args.slot}"
    except TopologyError as exc:
        print(str(exc))
        return 78
    print(success)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
