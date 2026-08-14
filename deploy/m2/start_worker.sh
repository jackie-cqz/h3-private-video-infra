#!/usr/bin/env bash
set -euo pipefail

H3_M2_REPO_ROOT="${H3_M2_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
H3_M2_RUNTIME_ROOT="${H3_M2_RUNTIME_ROOT:-${H3_M2_REPO_ROOT}/.m2_runtime}"
H3_WORKER_RAM_ROOT="${H3_WORKER_RAM_ROOT:-/dev/shm/h3-private-worker0}"
H3_WORKER_GPU="${H3_WORKER_GPU:-0}"
H3_WORKER_PORT="${H3_WORKER_PORT:-8188}"
H3_M2_PROFILE="${H3_M2_PROFILE:-compatibility_fp8}"

H3_WORKER_RAM_PARENT="$(dirname -- "${H3_WORKER_RAM_ROOT}")"
if [[ -L "${H3_WORKER_RAM_ROOT}" ]] || [[ ! -d "${H3_WORKER_RAM_PARENT}" ]]; then
  echo "WORKER_RAM_ROOT_NOT_TMPFS" >&2
  exit 78
fi
if [[ "$(findmnt -n -o FSTYPE -T "${H3_WORKER_RAM_PARENT}")" != "tmpfs" ]]; then
  echo "WORKER_RAM_ROOT_NOT_TMPFS" >&2
  exit 78
fi
if [[ ! "${H3_WORKER_GPU}" =~ ^[0-9]+$ ]] || [[ ! "${H3_WORKER_PORT}" =~ ^[0-9]+$ ]]; then
  echo "WORKER_BINDING_INVALID" >&2
  exit 78
fi
if [[ "${H3_M2_PROFILE}" != "production_int8" && "${H3_M2_PROFILE}" != "compatibility_fp8" ]]; then
  echo "WORKER_PROFILE_INVALID" >&2
  exit 78
fi

install -d -m 0700 "${H3_WORKER_RAM_ROOT}"
if [[ -L "${H3_WORKER_RAM_ROOT}" ]] || \
   [[ "$(findmnt -n -o FSTYPE -T "${H3_WORKER_RAM_ROOT}")" != "tmpfs" ]]; then
  echo "WORKER_RAM_ROOT_NOT_TMPFS" >&2
  exit 78
fi
for H3_WORKER_RAM_CHILD in input output temp user; do
  if [[ -L "${H3_WORKER_RAM_ROOT}/${H3_WORKER_RAM_CHILD}" ]]; then
    echo "WORKER_RAM_ROOT_NOT_TMPFS" >&2
    exit 78
  fi
done

install -d -m 0700 \
  "${H3_WORKER_RAM_ROOT}/input" \
  "${H3_WORKER_RAM_ROOT}/output" \
  "${H3_WORKER_RAM_ROOT}/temp" \
  "${H3_WORKER_RAM_ROOT}/user"

H3_WORKER_RAM_MOUNT="$(findmnt -n -o TARGET -T "${H3_WORKER_RAM_ROOT}")"
for H3_WORKER_RAM_CHILD in input output temp user; do
  if [[ -L "${H3_WORKER_RAM_ROOT}/${H3_WORKER_RAM_CHILD}" ]] || \
     [[ "$(findmnt -n -o FSTYPE -T "${H3_WORKER_RAM_ROOT}/${H3_WORKER_RAM_CHILD}")" != "tmpfs" ]] || \
     [[ "$(findmnt -n -o TARGET -T "${H3_WORKER_RAM_ROOT}/${H3_WORKER_RAM_CHILD}")" != "${H3_WORKER_RAM_MOUNT}" ]]; then
    echo "WORKER_RAM_ROOT_NOT_TMPFS" >&2
    exit 78
  fi
done

export CUDA_VISIBLE_DEVICES="${H3_WORKER_GPU}"
export TMPDIR="${H3_WORKER_RAM_ROOT}/temp"

# Python imports sitecustomize before a Python verifier can run.  Reject those
# hooks in shell and expose only the reviewed collision-free runtime package
# through a dedicated tmpfs import root.
for H3_PYTHON_STARTUP_HOOK in sitecustomize.py usercustomize.py; do
  if [[ -e "${H3_M2_REPO_ROOT}/${H3_PYTHON_STARTUP_HOOK}" ]]; then
    echo "PYTHON_IMPORT_BOUNDARY_INVALID" >&2
    exit 78
  fi
done
# Never reuse an import/custom-node directory.  A fresh, unpredictable tmpfs
# stage prevents stale or pre-positioned Python startup/custom-node hooks from
# executing before the verifier or Worker.
H3_WORKER_STAGE_ROOT="$(mktemp -d "${H3_WORKER_RAM_ROOT}/stage.XXXXXX")"
chmod 0700 "${H3_WORKER_STAGE_ROOT}"
if [[ -L "${H3_WORKER_STAGE_ROOT}" ]] || \
   [[ "$(findmnt -n -o TARGET -T "${H3_WORKER_STAGE_ROOT}")" != "${H3_WORKER_RAM_MOUNT}" ]]; then
  echo "PYTHON_IMPORT_BOUNDARY_INVALID" >&2
  exit 78
fi
H3_WORKER_IMPORT_ROOT="${H3_WORKER_STAGE_ROOT}/python"
install -d -m 0700 "${H3_WORKER_IMPORT_ROOT}"
install -d -m 0700 "${H3_WORKER_IMPORT_ROOT}/h3_private_runtime"
install -m 0600 \
  "${H3_M2_REPO_ROOT}/h3_private_runtime/__init__.py" \
  "${H3_M2_REPO_ROOT}/h3_private_runtime/ffmpeg_pipe.py" \
  "${H3_WORKER_IMPORT_ROOT}/h3_private_runtime/"
H3_WORKER_BASE="${H3_WORKER_STAGE_ROOT}/base"
H3_WORKER_PRIVATE_NODES="${H3_WORKER_BASE}/custom_nodes/h3_private_nodes"
install -d -m 0700 "${H3_WORKER_PRIVATE_NODES}"
install -m 0600 \
  "${H3_M2_REPO_ROOT}/custom_nodes/h3_private_nodes/__init__.py" \
  "${H3_M2_REPO_ROOT}/custom_nodes/h3_private_nodes/nodes.py" \
  "${H3_WORKER_PRIVATE_NODES}/"
mapfile -t H3_STAGE_FILES < <(
  find "${H3_WORKER_STAGE_ROOT}" -type f -printf '%P\n' | LC_ALL=C sort
)
mapfile -t H3_STAGE_LINKS < <(
  find "${H3_WORKER_STAGE_ROOT}" -type l -printf '%P\n'
)
H3_STAGE_EXPECTED=(
  "base/custom_nodes/h3_private_nodes/__init__.py"
  "base/custom_nodes/h3_private_nodes/nodes.py"
  "python/h3_private_runtime/__init__.py"
  "python/h3_private_runtime/ffmpeg_pipe.py"
)
if [[ "${H3_STAGE_FILES[*]}" != "${H3_STAGE_EXPECTED[*]}" ]] || \
   (( ${#H3_STAGE_LINKS[@]} != 0 )); then
  echo "PYTHON_IMPORT_BOUNDARY_INVALID" >&2
  exit 78
fi
export PYTHONPATH="${H3_WORKER_IMPORT_ROOT}"
export PYTHONDONTWRITEBYTECODE=1

"${H3_M2_RUNTIME_ROOT}/venv/bin/python" \
  "${H3_M2_REPO_ROOT}/deploy/m2/verify_runtime.py" \
  --profile "${H3_M2_PROFILE}" \
  --repo-root "${H3_M2_REPO_ROOT}" \
  --runtime-root "${H3_M2_RUNTIME_ROOT}"

exec "${H3_M2_RUNTIME_ROOT}/venv/bin/python" \
  "${H3_M2_RUNTIME_ROOT}/ComfyUI/main.py" \
  --listen 127.0.0.1 \
  --port "${H3_WORKER_PORT}" \
  --base-directory "${H3_WORKER_BASE}" \
  --models-directory "${H3_M2_RUNTIME_ROOT}/ComfyUI/models" \
  --input-directory "${H3_WORKER_RAM_ROOT}/input" \
  --output-directory "${H3_WORKER_RAM_ROOT}/output" \
  --temp-directory "${H3_WORKER_RAM_ROOT}/temp" \
  --user-directory "${H3_WORKER_RAM_ROOT}/user" \
  --database-url sqlite:///:memory: \
  --cuda-device "${H3_WORKER_GPU}" \
  --reserve-vram 2 \
  --cache-none \
  --preview-method none \
  --disable-metadata \
  --disable-auto-launch \
  --disable-api-nodes \
  --disable-all-custom-nodes \
  --whitelist-custom-nodes h3_private_nodes
