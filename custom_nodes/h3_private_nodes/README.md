# H3 private ComfyUI nodes

These ComfyUI v0.32 nodes implement the zero-persistence T2V/I2V boundary:

- `PrivateMemoryAssetLoad` consumes a one-use capability from
  `127.0.0.1:9189`, validates a bounded single-frame PNG/JPEG/WebP payload,
  decodes it directly to an `IMAGE` tensor, and best-effort wipes the source
  bytearray. It has no filename, path, URL, upload, or preview input.
- `PrivateProgressBridge` emits the sanitized `ENCODING` transition and passes
  the `VIDEO` object through unchanged.
- `PrivateVideoStreamOutput` calls `VIDEO.get_components()`, converts the image
  tensor to RGB24 and optional audio tensor to stereo 32 kHz signed PCM, then
  uses `h3_private_runtime.FFmpegPipeEncoder` to emit fragmented H.264/AAC-LC MP4
  chunks. No encoded result is returned from the node.

All callbacks use direct TCP connections to the compile-time endpoint
`127.0.0.1:9188`; proxy variables are ignored and the workflow has no URL,
host, port, filename, path, preview, or output-directory input.

The independent asset capability uses `Authorization: PrivateAsset <token>`
on fixed `GET /v1/asset`. It is scoped by the Gateway to one job/run/Worker
and the single `input_image` role, has a five-minute hard ceiling to cover
cold model loading, succeeds at most once, and is revoked immediately on
read, cancellation, failure, or executor cleanup. It never includes a job id
or filename in the Worker graph.

Callback protocol:

| Operation | Fixed path | Body |
|---|---|---|
| progress | `/v1/progress` | sequence plus sanitized stage/percent |
| encoded chunk | `/v1/result` | `application/octet-stream` |
| successful end | `/v1/complete` | sequence only |
| failure/cancel | `/v1/abort` | sequence plus allowlisted error code |

Every request carries `Authorization: PrivateCallback <internal token>`.
Result requests carry `X-H3-Sequence`; the bridge, chunks, and terminal event
share one strictly increasing sequence. A non-2xx response fails closed.

The Worker service must add the repository root to `PYTHONPATH` so the custom
node can import the reviewed collision-free `h3_private_runtime` package. Code and models remain
read-only in production; this extension does not need a writable directory.
