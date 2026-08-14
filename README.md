# H3 Private Video Infra

[简体中文](./docs/README.zh-CN.md)

A private-network video generation service for MiniMax H3. It provides an authenticated HTTPS gateway, fixed and auditable ComfyUI workflows, in-memory image input, multi-GPU scheduling, MP4 delivery, and explicit content-lifecycle controls.

> [!WARNING]
> This project is under active development and is not production-ready. Complete the deployment security checks, network hardening, log review, client end-to-end validation, and model-license review before exposing it to real users.

## Highlights

- Text-to-video and single-image image-to-video generation.
- Fixed `768×768` output with 5, 10, or 15 second durations at 24 fps.
- Optional generated audio encoded as AAC-LC alongside H.264 video.
- HTTPS REST API, SSE progress, bearer authentication, owner isolation, idempotency, rate limits, and stable error codes.
- Digest-pinned T2V and I2V workflows with strict node, field, path, and model allowlists.
- Reference images transferred from Gateway RAM through a one-use loopback capability; ComfyUI file uploads and filesystem image loaders remain disabled.
- Anonymous FFmpeg pipes with no Worker-side frame directory, preview, or temporary MP4.
- Four independently supervised GPU Workers, a global FIFO, per-Worker concurrency of one, and queue/owner/token quotas.
- Cgroup-aware host-memory pressure control with `NORMAL`, `PRESSURE`, `CRITICAL`, and `EMERGENCY` states.
- Deployment-selected final-result storage: in-memory by default, or an explicitly controlled short-lived disk cache.

Model weights, ComfyUI checkouts, virtual environments, credentials, generated media, and runtime state are intentionally excluded from this repository.

## Architecture

```text
Remote client
    │ HTTPS: JSON / SSE / raw image bytes / MP4 bytes
    ▼
FastAPI Gateway (one process)
    ├── authentication, ownership, rate limits
    ├── in-memory Job Registry and global FIFO
    ├── in-memory asset lifecycle
    └── memory or controlled-disk final-result store
             │ loopback only
             ├── Worker 0 ── GPU 0 ── ComfyUI :8188
             ├── Worker 1 ── GPU 1 ── ComfyUI :8189
             ├── Worker 2 ── GPU 2 ── ComfyUI :8190
             └── Worker 3 ── GPU 3 ── ComfyUI :8191
                    │
                    └── private progress, memory-asset, and video-output nodes
                              └── anonymous FFmpeg pipes
```

The Gateway is the only client-facing service. ComfyUI, the asset broker, and result callbacks must remain bound to loopback.

## Supported API profile

| Capability | Supported values |
|---|---|
| Modes | `t2v`, single-image `i2v` |
| Resolution | `768×768` |
| Duration | `5`, `10`, `15` seconds |
| Frame rate | 24 fps |
| Audio | on or off |
| Result | H.264/AAC-LC MP4 |
| Progress | polling and SSE |
| Download | complete response from byte zero; Range is not supported |
| Result lifetime | ACK, DELETE, hard TTL, failure, cancellation, or shutdown |

Clients should discover the effective limits and enabled modes through `GET /v1/capabilities` instead of hard-coding server assumptions.

## Requirements

For development and automated tests:

- Python `3.13`
- FFmpeg and ffprobe for media integration tests

The currently qualified real-generation host uses:

- 4× NVIDIA A100 40GB
- NVIDIA r560 with the CUDA 12.6 compatibility path
- the FP8 H3 model profile
- at least 384 GiB of cgroup-aware effective host memory
- exact ComfyUI, PyTorch, workflow, model-size, and SHA-256 identities from [`deploy/m2/runtime.lock.json`](./deploy/m2/runtime.lock.json)

These values describe the tested baseline, not a universal minimum hardware guarantee. The launcher does not download models or packages and does not silently fall back to another runtime profile.

## Install and test

```bash
git clone https://github.com/jackie-cqz/h3-private-video-infra.git
cd h3-private-video-infra

python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest
```

## Credentials

The Gateway reads credentials from a protected file, preferably on tmpfs or through a service-manager credential mount. The file must not be committed.

```json
{
  "version": 1,
  "tokens": [
    {
      "kid": "local",
      "owner_id": "internal-research",
      "secret": "REPLACE_WITH_32_BYTE_BASE64URL_SECRET",
      "enabled": true
    }
  ]
}
```

Generate a secret with:

```bash
python3.13 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

The client bearer value is `h3p.<kid>.<secret>`. The credential document stores only the `secret` field, not the composed bearer value. Plaintext token environment variables are rejected.

## Run the development Gateway

The default backend is a deterministic Mock Worker suitable for API and client integration. It does not require a GPU.

After preparing a mode-`0600` credential file and a TLS certificate:

```bash
export H3_CREDENTIALS_FILE=/run/credentials/h3-tokens.json
export H3_TLS_CERT_FILE=/run/credentials/h3-gateway.crt
export H3_TLS_KEY_FILE=/run/credentials/h3-gateway.key

.venv/bin/uvicorn app.main:create_app \
  --factory \
  --host 127.0.0.1 \
  --port 8000 \
  --workers 1 \
  --no-access-log \
  --ssl-certfile "$H3_TLS_CERT_FILE" \
  --ssl-keyfile "$H3_TLS_KEY_FILE"
```

The external client contract is HTTPS-only. Certificates must cover the Gateway DNS name or IP address, and clients must validate a trusted CA. Plain HTTP is reserved for process-local tests.

## Run the GPU service

Prepare the pinned ComfyUI checkout, privacy patch, Python environment, and model files by following the [single-GPU runtime guide](./deploy/m2/README.md). Start the fixed four-Worker topology with:

```bash
H3_M4_PROFILE=compatibility_fp8 bash deploy/m4/start_workers.sh
```

Then start a Gateway configured for the same FP8 profile:

```bash
export H3_ENVIRONMENT=production
export H3_WORKER_BACKEND=comfy
export H3_COMFY_WORKER_COUNT=4
export H3_COMFY_PORT=8188
export H3_COMFY_MODEL_VARIANT=fp8_scaled
export H3_CREDENTIALS_FILE=/run/credentials/h3-tokens.json
export H3_MAX_QUEUE_SIZE=16
export H3_MAX_OWNER_SUBMITTED_JOBS=8
export H3_MAX_TOKEN_RUNNING_JOBS=4
export H3_RESULT_STORAGE_MODE=memory

.venv/bin/uvicorn app.main:create_app \
  --factory \
  --host 0.0.0.0 \
  --port 8000 \
  --workers 1 \
  --no-access-log \
  --ssl-certfile /run/credentials/h3-gateway.crt \
  --ssl-keyfile /run/credentials/h3-gateway.key
```

Binding to `0.0.0.0` does not make the service safe for the public Internet. Restrict it to a reviewed private network using host firewall rules or a trusted reverse proxy. See the [four-GPU deployment guide](./deploy/m4/README.md) for topology, recovery, and memory-pressure settings.

## Client usage

The public protocol is documented in [H3_Private_Server_CLIENT_API.md](./H3_Private_Server_CLIENT_API.md). The result endpoint returns standard MP4 bytes; a client does not need a separate media-receiver service.

The repository includes a small HTTPS T2V client. Store the complete bearer token in a mode-`0600` file at `/dev/shm/h3-private-client-token`, then run:

```bash
.venv/bin/python scripts/generate_from_service.py \
  --base-url https://gateway.example.internal:8000 \
  --ca-file /path/to/private-ca.pem \
  --duration 5 \
  --steps 20
```

With no positional argument, the client reads the Prompt interactively so it does not enter shell history. It downloads the MP4, validates size and SHA-256, writes the verified media to a private local directory, and then acknowledges the server result.

The I2V flow is:

1. Create an `i2v` job.
2. Read the server-generated `asset_id` from the response.
3. Upload raw PNG, JPEG, or WebP bytes with content length and SHA-256 headers.
4. Submit the job with an empty request body.
5. Poll or consume SSE until the result is ready.
6. Download and verify the MP4.
7. Send ACK with `size_bytes` and `sha256`.

Do not put the image in JSON, Base64, multipart, or a server filesystem path.

## Result storage and privacy

### Memory mode

`memory` is the default. Inputs, Prompts, intermediate data, and the final MP4 remain in application-managed RAM/VRAM. ACK, DELETE, TTL expiry, failure, cancellation, and shutdown trigger best-effort overwrite and reference release. The application does not create a final media file in this mode.

This is not an absolute claim of physical non-recoverability. A strict zero-persistence deployment also requires disabled swap and core dumps, controlled administrator access, audited logs, and production startup checks.

### Persistent mode

`persistent` allows only the final encoded MP4 to enter an operator-created dedicated result directory. Inputs, Prompts, latent state, frames, and intermediate audio remain on the memory path. The store uses random mode-`0600` files, no-replace atomic publication, capacity limits, minimum-free-space checks, and lifecycle deletion.

This mode is a short-lived result cache, not a gallery, archive, or restart-recovery mechanism. It does not qualify as zero-persistence.

## Security boundaries

- Job-scoped APIs require authentication and owner matching.
- Unknown jobs and cross-owner access produce the same not-found response.
- Arbitrary ComfyUI graphs, external paths, shell nodes, and general network nodes are rejected.
- Production mode rejects Mock Workers, multiple ASGI workers, debug/access logging, and missing credentials.
- Logs use an allowlist and exclude Prompts, media, full job IDs, hashes, paths, and workflow bodies.
- Workers are loopback-only and run with previews, API nodes, default uploads, and persistent SQLite disabled.
- A failed task is not automatically replayed on another GPU.

These controls are not a security certification. Review the [product requirements](./H3_Private_Server_PRD.md), [priority plan](./H3_Private_Server_PRIORITY_PLAN.md), and [implementation evidence](./H3_Private_Server_PROGRESS.md) before deployment.

## Repository layout

```text
app/                Gateway, scheduling, Worker, storage, and security code
custom_nodes/       reviewed private ComfyUI nodes
deploy/             runtime locks, launchers, patches, and deployment checks
h3_private_runtime/ minimal runtime copied into Worker tmpfs
scripts/            client and real-host validation commands
tests/              unit, contract, privacy, and failure tests
workflows/          digest-pinned T2V and I2V workflows
```

## Documentation

- [Client API](./H3_Private_Server_CLIENT_API.md)
- [Product requirements](./H3_Private_Server_PRD.md)
- [Priority plan](./H3_Private_Server_PRIORITY_PLAN.md)
- [Progress and validation evidence](./H3_Private_Server_PROGRESS.md)
- [Preflight record](./H3_Private_Server_P0_PREFLIGHT.md)
- [Single-GPU runtime guide](./deploy/m2/README.md)
- [Four-GPU deployment guide](./deploy/m4/README.md)

## License

Model weights are not included. Before downloading, running, or serving MiniMax H3, independently review the model license, Acceptable Use Policy, territory restrictions, deployment entity, and hosted-service obligations.

This repository does not currently include a code `LICENSE` file. Public visibility does not grant permission to copy, modify, or redistribute the code until an explicit license is added.
