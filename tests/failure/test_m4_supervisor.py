from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
START_WORKERS = ROOT / "deploy" / "m4" / "start_workers.sh"


def test_one_worker_exit_restarts_only_its_fixed_slot(tmp_path: Path) -> None:
    fake_root = tmp_path / "fake-repo"
    python = fake_root / ".m2_runtime" / "venv" / "bin" / "python"
    worker = fake_root / "deploy" / "m2" / "start_worker.sh"
    python.parent.mkdir(parents=True)
    worker.parent.mkdir(parents=True)
    marker = tmp_path / "supervisor-events"
    python.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
command_name="$2"
slot=""
previous=""
for argument in "$@"; do
  if [[ "${previous}" == "--slot" ]]; then slot="${argument}"; fi
  previous="${argument}"
done
if [[ "${command_name}" == "wait-slot" ]]; then
  echo "recovered-${slot}" >>"${H3_TEST_MARKER}"
fi
exit 0
"""
    )
    python.chmod(0o700)
    worker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
count_file="${H3_TEST_ROOT}/count-${H3_WORKER_GPU}"
count=0
if [[ -f "${count_file}" ]]; then count="$(<"${count_file}")"; fi
count="$((count + 1))"
echo "${count}" >"${count_file}"
if [[ "${H3_WORKER_GPU}" == "0" && "${count}" == "1" ]]; then
  sleep 0.05
  exit 42
fi
trap 'exit 0' TERM INT
while true; do sleep 0.1; done
"""
    )
    worker.chmod(0o700)
    environment = {
        **os.environ,
        "H3_M4_REPO_ROOT": str(fake_root),
        "H3_TEST_ROOT": str(tmp_path),
        "H3_TEST_MARKER": str(marker),
    }
    process = subprocess.Popen(
        ("bash", str(START_WORKERS)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if marker.exists() and "recovered-0" in marker.read_text().splitlines():
                break
            if process.poll() is not None:
                raise AssertionError("M4 supervisor exited with healthy peers")
            time.sleep(0.02)
        else:
            raise AssertionError("failed Worker slot was not restarted")

        assert (tmp_path / "count-0").read_text().strip() == "2"
        assert all(
            (tmp_path / f"count-{slot}").read_text().strip() == "1"
            for slot in (1, 2, 3)
        )
        assert process.poll() is None
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
