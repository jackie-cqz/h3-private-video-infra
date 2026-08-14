# M2 single-card runtime

`runtime.lock.json` is the auditable source of truth for ComfyUI, PyTorch,
workflow and model identities. Runtime files and model weights live under
`.m2_runtime/` and are intentionally ignored by source control.

The selected M2 baseline is the explicitly named `compatibility_fp8` profile
on the current r560 driver and CUDA 12.6. The name is retained for lock-file
compatibility, but DEC-019 makes this the active first-run and qualification
path. `production_int8` requires r580+ and CUDA 13.0 and is a conditional later
optimization only if the FP8 baseline misses the measured acceptance limits.

Before starting a Worker:

1. Checkout the exact ComfyUI commit recorded in the lock, then apply the
   reviewed privacy patch exactly once:

   ```bash
   git -C .m2_runtime/ComfyUI rev-parse HEAD
   git -C .m2_runtime/ComfyUI apply --check \
     ../../deploy/m2/patches/comfyui-zero-persistence.patch
   git -C .m2_runtime/ComfyUI apply \
     ../../deploy/m2/patches/comfyui-zero-persistence.patch
   ```

   The launcher verifies all three patched file digests and that these three
   reviewed files are the only ComfyUI working-tree changes. Reapplying fails
   closed.
2. Verify every model size and SHA-256 from the lock file.
3. Place Worker input/output/temp/user beneath a dedicated tmpfs. The launcher
   defaults to `/dev/shm/h3-private-worker0` and refuses a persistent parent.
4. The launcher copies only the digest-pinned `h3_private_runtime` package and
   the exact two executable `h3_private_nodes` source files to a fresh Worker tmpfs
   import/base tree. Repository siblings, bytecode caches and startup hooks are
   not on the Worker import or custom-node path. Those two source files
   register three reviewed node classes: progress, video stream output, and
   M3's one-use in-memory image loader.
5. Start the selected FP8 profile with `bash deploy/m2/start_worker.sh`. The
   launcher verifies the exact source, package, GPU, FFmpeg, model size and
   model SHA-256 inventory before binding one visible GPU to
   `127.0.0.1:8188`, disables previews, metadata and API nodes, and uses an
   in-memory SQLite database.

The launcher defaults to `compatibility_fp8` on this host. An operator may set
`H3_M2_PROFILE=compatibility_fp8` explicitly for auditability. It never falls
back automatically; `production_int8` remains an explicit, separately
verified optimization profile.

The Worker verifier profile and Gateway workflow model must be configured as
one reviewed pair; they use intentionally different enum names:

| Worker launcher | Gateway process |
| --- | --- |
| `H3_M2_PROFILE=production_int8` | `H3_COMFY_MODEL_VARIANT=int8_convrot` |
| `H3_M2_PROFILE=compatibility_fp8` | `H3_COMFY_MODEL_VARIANT=fp8_scaled` |

Do not mix rows. The Gateway and Worker now both default to the selected FP8
row; production automation should still set both variables explicitly.

The launcher never downloads packages or models and never creates media on a
persistent filesystem. Deployment automation must fail closed if model hashes,
the tmpfs check, loopback binding or the custom-node inventory differs.
