# M4 fixed four-worker topology

M4-01 maps four independent ComfyUI processes exactly as follows:

| Worker | Physical GPU | Loopback port | RAM root |
|---|---:|---:|---|
| `comfy-worker-0` | 0 | 8188 | `/dev/shm/h3-private-worker0` |
| `comfy-worker-1` | 1 | 8189 | `/dev/shm/h3-private-worker1` |
| `comfy-worker-2` | 2 | 8190 | `/dev/shm/h3-private-worker2` |
| `comfy-worker-3` | 3 | 8191 | `/dev/shm/h3-private-worker3` |

Start all four with the locked FP8 profile:

```bash
H3_M4_PROFILE=compatibility_fp8 bash deploy/m4/start_workers.sh
```

The coordinator rejects hosts without GPU indices 0–3, assigns each child the
same physical slot in both `CUDA_VISIBLE_DEVICES` and ComfyUI's
`--cuda-device`, plus a distinct tmpfs tree and fixed port. Readiness also
maps every Worker PID through NVIDIA's compute-app inventory and requires four
different physical GPU UUIDs; this catches a child CLI that would otherwise
override the inherited environment and silently concentrate all Workers on
GPU0. It waits until all four report exactly one CUDA device and all three
private nodes, and stops startup if the topology is incomplete. During service, a
single child exit does not stop its peers: the coordinator quarantines that
slot, validates and scrubs only its reviewed tmpfs tree, restarts the same
GPU/port binding, and requires the PID binding, loopback health and private
nodes to pass again. Repeated restart or scrub failure leaves that slot
unavailable while the other Workers continue. Logs are mode-0600 files under
`/dev/shm`, replaced on restart and removed at shutdown.

Configure the Gateway to use the same topology:

```bash
export H3_WORKER_BACKEND=comfy
export H3_COMFY_WORKER_COUNT=4
export H3_COMFY_PORT=8188
export H3_COMFY_MODEL_VARIANT=fp8_scaled
export H3_MAX_QUEUE_SIZE=16
export H3_MAX_OWNER_SUBMITTED_JOBS=8
export H3_MAX_TOKEN_RUNNING_JOBS=4
```

M4-01 establishes process/GPU/port isolation and Gateway routing. M4-02 uses
one process-local global FIFO shared by all four actors. Each actor can own one
job only; the queue holds at most 16 waiting jobs, one owner can have at most
8 queued plus running jobs, and one credential can have at most 4 running
jobs. Admission, dequeue, cancellation and release all re-check content-free
accounting invariants. If the FIFO head has exhausted its Token run slots,
later jobs do not bypass it. A claimed job is never automatically replayed on
another Worker.

M4-03 adds execution isolation on top of that admission policy. GPU OOM,
encoding abort and generic generation failures put only the assigned executor
in `DEGRADED`; transport/process loss puts it in `OFFLINE`. The failed job is
terminalized and scrubbed exactly once, never replayed on a peer. Scheduler
actors quarantine unexpected executor exceptions, while healthy actors keep
draining the global FIFO. A recovery monitor must quiesce the restarted
Worker, re-check the three private nodes and exactly one CUDA device, and pass
health before that slot can return to `IDLE`.

M4-04 freezes a cgroup-aware, swap-exclusive target-host memory profile:

| Level | Effective available RAM | Action |
|---|---:|---|
| `NORMAL` | above 160 GiB | accept jobs and assets; READY hard TTL 600s |
| `PRESSURE` | at or below 160 GiB | reject assets above 8 MiB; cap new and existing READY TTL at 120s |
| `CRITICAL` | at or below 96 GiB | also reject create/submit and purge one oldest READY result per 2s sample |
| `EMERGENCY` | at or below 64 GiB | also cancel queued work and purge every non-running job; never cancel RUNNING/ENCODING solely for host pressure |

The qualified host must expose at least 384 GiB effective RAM. Recovery uses a
16 GiB hysteresis and three consecutive 2-second samples, one level at a time;
an existing shortened hard deadline is never extended. `/v1/health` exposes
only the level, never exact memory sizes. Sampler failure fails closed to
`EMERGENCY`; cleanup failures retain lifecycle handles and retry. Swap is never
included in available capacity and remains prohibited by the M5 startup gate.
The qualified profile is explicit and may be overridden only as a reviewed
deployment decision:

```bash
export H3_MEMORY_MINIMUM_EFFECTIVE_BYTES=412316860416
export H3_MEMORY_PRESSURE_AVAILABLE_BYTES=171798691840
export H3_MEMORY_CRITICAL_AVAILABLE_BYTES=103079215104
export H3_MEMORY_EMERGENCY_AVAILABLE_BYTES=68719476736
export H3_MEMORY_RECOVERY_HYSTERESIS_BYTES=17179869184
export H3_MEMORY_RECOVERY_SAMPLES=3
export H3_MEMORY_POLL_INTERVAL_SECONDS=2
export H3_MEMORY_PRESSURE_RESULT_TTL_SECONDS=120
export H3_MEMORY_PRESSURE_LARGE_ASSET_BYTES=8388608
```

The read-only target-host snapshot is:

```bash
.venv/bin/python deploy/m4/memory_profile.py
```

M4-05 combines deterministic control-plane and real-media evidence. The unit
matrix keeps one four-slot scheduler alive through 1/2/4 concurrency and five
waves of four jobs (20 total), then checks READY accumulation, slow/interrupted
readers, all four memory levels and fault injection. With the four Workers
already running, execute the bounded target-host media matrix with:

```bash
.venv/bin/python scripts/m4_load_validation.py --timeout-seconds 7200
```

It submits four 768×768, 15-second H3 jobs together, requires four physical
Worker slots, waits for four READY results before downloading, then validates
a slow reader, an interrupted reader followed by a byte-zero retry, ffprobe,
ACK→410, persistent-file inventory, Worker RAM I/O cleanup and aggregate
memory/GPU/RSS peaks. It stores no generated MP4. Stop the coordinator after
the report; its shutdown plus `worker_topology.py scrub-slot` removes the
reviewed tmpfs content.

The 2026-08-14 qualified run completed in 530.492 seconds, remained `NORMAL`
with 354.61 GiB minimum effective available RAM, and reached aggregate peaks
of 106,762 MiB GPU memory and 143,560 MiB Worker RSS. Lower deployment limits
remain permitted; the values above are the qualified P0 profile and
configuration rejects queue/owner/token limits above 16/8/4.
