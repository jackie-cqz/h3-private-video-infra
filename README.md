# H3 Private Server

M1 implements the in-memory Gateway protocol against deterministic Mock
Workers. M2 adds the fixed single-card T2V ComfyUI execution chain, private
progress/output nodes, anonymous FFmpeg encoding, zero-persistence Worker
patch, fail-closed runtime verifier, and a deployment-selected final-result
backend. M3 adds the fixed single-image I2V graph and a one-use loopback
capability that transfers the verified image from Gateway RAM directly into
the Worker decoder; ComfyUI's upload and filesystem image loaders remain
disabled. The current host has completed the real single-card H3 FP8 T2V
qualification on r560/CUDA 12.6; INT8/r580 remains only a conditional later
optimization. See
[the progress record](./H3_Private_Server_PROGRESS.md) and
[the M2 deployment guide](./deploy/m2/README.md). M4 fixes four independent
GPU Worker slots, one global FIFO and a cgroup-aware four-level host-memory
policy; see [the M4 deployment guide](./deploy/m4/README.md).

## Development setup

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest
```

## Local run

Create a credentials file on a RAM-backed or otherwise protected path. Tokens use `h3p.<kid>.<base64url-secret>` and the decoded secret must contain at least 32 bytes.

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

The client bearer value is `h3p.<kid>.<secret>`; for the example above it starts with `h3p.local.`. The credentials file stores the `secret` field, not the composed bearer value.

Generate a secret with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`. For a zero-downtime rotation, add a second `kid` with the same `owner_id`, atomically replace the mode-`0600` credentials file, and send the Gateway `SIGHUP`. After clients move to the new credential, remove the old entry and send `SIGHUP` again. An invalid reload is rejected while the last valid in-memory snapshot remains active.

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
  --ssl-certfile "${H3_TLS_CERT_FILE}" \
  --ssl-keyfile "${H3_TLS_KEY_FILE}"
```

The public client contract is HTTPS-only. The certificate must contain the
Gateway DNS name or IP address in its Subject Alternative Name, and clients
must validate it against a trusted CA (or an explicitly supplied private CA).
TLS may instead terminate at a reviewed private reverse proxy; the Worker and
callback ports remain loopback-only. Plain HTTP is reserved for process-local
ASGI tests and is not a client transport.

The default development backend remains Mock. It keeps jobs, prompts, assets,
events, idempotency data and mock MP4 results in one process's RAM. Restarting
the process intentionally loses every job. Production configuration is
required to select the Comfy backend and fails closed if it is left on Mock.

For the qualified 4×A100 host, M4 uses effective available RAM thresholds of
160/96/64 GiB for `PRESSURE`/`CRITICAL`/`EMERGENCY`, with a 384 GiB minimum
effective-memory startup boundary, 16 GiB hysteresis and three consecutive
2-second recovery samples. Swap capacity is never counted. Run the read-only
operator check with `.venv/bin/python deploy/m4/memory_profile.py`; the full
actions and environment variables are documented in the M4 deployment guide.

## Final MP4 result storage

Result storage is a deployment-level operator choice. It cannot be selected
per job, and clients cannot provide or receive a server filesystem path. The
default is `memory`: the input image, prompt, workflow parameters,
intermediate frames and final MP4 all stay in RAM/VRAM. This is the only mode
that qualifies as Zero-persistence.

`persistent` changes only the final encoded MP4 into a short-lived,
disk-backed lifecycle cache. Inputs, prompts and intermediate frames remain
in RAM/VRAM. This mode is not an archive and does not provide restart
recovery: a result is deleted on acknowledgement, explicit job deletion, TTL
expiry, job failure/cancellation or Gateway shutdown, and managed orphan
files from a previous process are removed at startup. Selecting this mode
therefore deliberately opts out of the Zero-persistence acceptance profile.
The Worker and FFmpeg still use anonymous pipes; the controlled Gateway
`.part` to `.mp4` publication inside the dedicated result directory is the
only permitted temporary-media exception.

For persistent mode, pre-create an absolute, dedicated directory owned by the
Gateway's effective user with permissions exactly `0700`. It must not be a
symlink and must not contain unrelated files. For example, as an administrator:

```bash
install -d -m 0700 -o h3-gateway -g h3-gateway /srv/h3-final-results
```

Then set these process-level variables before starting the Gateway:

```bash
export H3_RESULT_STORAGE_MODE=persistent
export H3_RESULT_STORAGE_DIRECTORY=/srv/h3-final-results
export H3_RESULT_STORAGE_QUOTA_BYTES=8589934592
export H3_RESULT_STORAGE_MIN_FREE_BYTES=1073741824
```

The quota must be at least `H3_MAX_RESULT_BYTES` (512 MiB by default). The
minimum-free setting reserves filesystem headroom in addition to the bounded
result quota. Startup fails closed if the directory ownership, permissions,
contents or single-process lock is unsafe; write/quota failures never fall
back silently to memory or another path. To return to the default profile,
set `H3_RESULT_STORAGE_MODE=memory` and omit
`H3_RESULT_STORAGE_DIRECTORY`.

## Single-image I2V demo

Start the locked Worker as described in the deployment guide, then run the
demo client with a PNG, JPEG, or WebP first frame (maximum 32 MiB):

```bash
.venv/bin/python scripts/generate_demo_video.py \
  --image /absolute/path/reference.png \
  --prompt "The subject slowly turns toward the camera; stable composition" \
  --steps 20 \
  --native \
  --output ./h3_i2v_demo.mp4
```

The image is read by this client and uploaded as raw bytes. The Gateway keeps
it in RAM, hands it to the Worker through a one-use `127.0.0.1:9189`
capability, and wipes the source buffer on read or any terminal path. The
Worker accepts only the digest-pinned `PrivateMemoryAssetLoad` graph and
decodes directly to a tensor; it never calls `/upload/image`, `LoadImage`, or
creates an input file. The demo client itself deliberately writes the final
MP4 named by `--output`; run the client on another machine if that file should
not exist on the server.
