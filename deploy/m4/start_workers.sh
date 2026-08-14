#!/usr/bin/env bash
set -euo pipefail

H3_M4_REPO_ROOT="${H3_M4_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
H3_M4_PROFILE="${H3_M4_PROFILE:-compatibility_fp8}"
H3_M4_PYTHON="${H3_M4_REPO_ROOT}/.m2_runtime/venv/bin/python"

if [[ "${H3_M4_PROFILE}" != "production_int8" && "${H3_M4_PROFILE}" != "compatibility_fp8" ]]; then
  echo "WORKER_PROFILE_INVALID" >&2
  exit 78
fi

"${H3_M4_PYTHON}" "${H3_M4_REPO_ROOT}/deploy/m4/worker_topology.py" validate-host

H3_M4_PIDS=("" "" "" "")
H3_M4_LOGS=("" "" "" "")
H3_M4_STOPPING=0

cleanup() {
  H3_M4_STOPPING=1
  for H3_M4_PID in "${H3_M4_PIDS[@]}"; do
    [[ -n "${H3_M4_PID}" ]] || continue
    kill -TERM "${H3_M4_PID}" 2>/dev/null || true
  done
  for H3_M4_PID in "${H3_M4_PIDS[@]}"; do
    [[ -n "${H3_M4_PID}" ]] || continue
    wait "${H3_M4_PID}" 2>/dev/null || true
  done
  for H3_M4_LOG in "${H3_M4_LOGS[@]}"; do
    [[ -n "${H3_M4_LOG}" ]] || continue
    rm -f -- "${H3_M4_LOG}"
  done
}
trap cleanup EXIT INT TERM HUP

start_slot() {
  local H3_M4_SLOT="$1"
  if [[ -n "${H3_M4_LOGS[${H3_M4_SLOT}]}" ]]; then
    rm -f -- "${H3_M4_LOGS[${H3_M4_SLOT}]}"
  fi
  H3_M4_LOG="$(mktemp "/dev/shm/h3-private-worker${H3_M4_SLOT}.log.XXXXXX")"
  H3_M4_LOGS[${H3_M4_SLOT}]="${H3_M4_LOG}"
  chmod 0600 "${H3_M4_LOG}"
  H3_M2_REPO_ROOT="${H3_M4_REPO_ROOT}" \
  H3_WORKER_RAM_ROOT="/dev/shm/h3-private-worker${H3_M4_SLOT}" \
  H3_WORKER_GPU="${H3_M4_SLOT}" \
  H3_WORKER_PORT="$((8188 + H3_M4_SLOT))" \
  H3_M2_PROFILE="${H3_M4_PROFILE}" \
    bash "${H3_M4_REPO_ROOT}/deploy/m2/start_worker.sh" \
      >"${H3_M4_LOG}" 2>&1 &
  H3_M4_PIDS[${H3_M4_SLOT}]="$!"
}

restart_slot() {
  local H3_M4_SLOT="$1"
  local H3_M4_OLD_PID="${H3_M4_PIDS[${H3_M4_SLOT}]}"
  wait "${H3_M4_OLD_PID}" 2>/dev/null || true
  while (( H3_M4_STOPPING == 0 )); do
    echo "M4_WORKER_RESTART slot=${H3_M4_SLOT}" >&2
    if ! "${H3_M4_PYTHON}" \
      "${H3_M4_REPO_ROOT}/deploy/m4/worker_topology.py" \
      scrub-slot --slot "${H3_M4_SLOT}"; then
      sleep 2
      continue
    fi
    start_slot "${H3_M4_SLOT}"
    if "${H3_M4_PYTHON}" \
      "${H3_M4_REPO_ROOT}/deploy/m4/worker_topology.py" \
      wait-slot --slot "${H3_M4_SLOT}" \
      --pid "${H3_M4_PIDS[${H3_M4_SLOT}]}"; then
      return 0
    fi
    kill -TERM "${H3_M4_PIDS[${H3_M4_SLOT}]}" 2>/dev/null || true
    wait "${H3_M4_PIDS[${H3_M4_SLOT}]}" 2>/dev/null || true
    sleep 2
  done
}

for H3_M4_SLOT in 0 1 2 3; do
  "${H3_M4_PYTHON}" "${H3_M4_REPO_ROOT}/deploy/m4/worker_topology.py" \
    scrub-slot --slot "${H3_M4_SLOT}"
  start_slot "${H3_M4_SLOT}"
done

H3_M4_WAIT_ARGS=()
for H3_M4_PID in "${H3_M4_PIDS[@]}"; do
  H3_M4_WAIT_ARGS+=(--pid "${H3_M4_PID}")
done
"${H3_M4_PYTHON}" "${H3_M4_REPO_ROOT}/deploy/m4/worker_topology.py" \
  wait-ready "${H3_M4_WAIT_ARGS[@]}"

while (( H3_M4_STOPPING == 0 )); do
  for H3_M4_SLOT in 0 1 2 3; do
    H3_M4_PID="${H3_M4_PIDS[${H3_M4_SLOT}]}"
    if ! kill -0 "${H3_M4_PID}" 2>/dev/null; then
      restart_slot "${H3_M4_SLOT}"
    fi
  done
  sleep 1
done
