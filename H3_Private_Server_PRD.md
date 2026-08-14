# H3 私有视频生成系统——远程服务端 PRD

> 文档版本：v1.0  
> 文档状态：Draft  
> 日期：2026-08-12  
> 对应客户端文档：`H3_Private_Client_PRD.md`

---

## 1. 产品概述

### 1.1 产品名称

**H3 Private Server（H3 私有视频生成服务端）**

### 1.2 产品定位

部署于 4×40GB NVIDIA A100 服务器上的私有视频生成服务。服务端使用量化 MiniMax H3 和 Headless ComfyUI 作为推理执行层，对外提供简化、稳定的 REST + SSE API。用户输入、Prompt、中间张量、生成音视频和最终 MP4 只在 RAM/VRAM 中短暂存在，不写入持久化磁盘；客户端确认下载成功后立即清理，未确认结果按 TTL 自动销毁。

### 1.3 关键产品原则

1. **Zero-persistence，而非绝对不可观测。**
   - 目标是任务结束后无法从正常文件、日志、缓存、历史记录和崩溃转储中找到用户内容。
   - 不承诺防御拥有 root 权限的管理员在任务执行期间主动抓取 RAM/VRAM。

2. **外部 API 与 ComfyUI 解耦。**
   - 客户端只提交业务参数。
   - 服务端生成固定、经过白名单校验的 ComfyUI workflow。
   - 不允许外部提交任意节点图。

3. **单卡单 Worker。**
   - 4 张 A100 各运行一个独立 H3 Worker。
   - 单 Worker 同时只执行一个生成任务。
   - 四卡用于并发，不在 MVP 中实现单任务四卡切分。

4. **结果先下载后销毁。**
   - 结果在内存中保留有限 TTL。
   - 客户端完成大小与摘要校验后发送 ACK。
   - ACK 或 TTL 到期后立即清理。

---

## 2. 部署前提

### 2.1 硬件

- GPU：4×NVIDIA A100 40GB；
- 主机内存：建议 384GB，最低按实测确定；
- 模型存储：本地持久化 NVMe，仅保存模型、代码和依赖；
- 网络：推荐 WireGuard/Tailscale/专用 VPN；
- 操作系统：Linux；
- Swap：关闭；
- GPU 策略：一张卡对应一个 ComfyUI Worker。

### 2.2 模型与运行时

MVP 推荐：

- H3 FL2VA 量化主模型；
- H3 对应 Qwen3-VL 量化文本编码器；
- H3 Video VAE；
- H3 Audio VAE；
- ComfyUI 0.30.0 或更高的已验证固定版本；
- 固定的 workflow JSON 模板；
- 自定义内存输入节点和内存输出节点。

建议初始模型：

```text
minimax_h3_fl2va_pruned_int8_convrot.safetensors
qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors
minimax_h3_video_vae_fp16.safetensors
minimax_h3_audio_vae_fp32.safetensors
```

生产前需要在 A100 上对 INT8 ConvRot 与备用量化路径进行性能和质量实测。

### 2.3 许可证前置检查

上线前必须确认：

- 服务器所在地；
- 使用主体所在地；
- 使用场景属于个人研究、内部服务还是对外 Hosted Service；
- MiniMax H3 当前许可证的地域、使用限制和通知要求；
- 是否需要另行书面授权或合规控制。

该检查属于 P0 上线门槛，不由技术实现替代。

---

## 3. 产品目标

### 3.1 核心目标

1. 在 4×A100 上提供最多 4 路并发的 H3 768p 视频生成。
2. 支持 T2V 和 I2V，输出 24fps MP4，并可包含 H3 原生立体声音频。
3. 输入媒体、Prompt、workflow 参数、latent、视频帧、音频和最终 MP4 不进入持久化磁盘。
4. 对外只开放安全网关，不开放 ComfyUI UI、ComfyUI API 端口和 Worker 端口。
5. 提供创建任务、上传资产、提交、进度订阅、下载、ACK、取消和销毁 API。
6. 服务端进程重启后不恢复任何用户任务，以避免持久化任务数据。
7. 日志与监控不记录用户内容。

### 3.2 成功指标

- 100% 的成功任务最终通过 `video/mp4` 返回客户端。
- 客户端 ACK 后 5 秒内，任务状态变为 PURGED。
- READY 结果超过 TTL 后 30 秒内完成自动销毁。
- 持久化文件系统扫描中不存在输入媒体、输出媒体、Prompt、缩略图和 ComfyUI workflow 历史副本。
- 正常任务的状态事件延迟不超过 2 秒。
- 4 个 Worker 可独立运行，单 Worker 故障不导致其他运行任务中止。
- 请求体、Prompt 和媒体内容不出现在应用日志、访问日志和 traceback 中。

---

## 4. 非目标

MVP 不包含：

- 防止 root 或宿主机管理员在任务运行时主动读内存；
- GPU 机密计算或可信执行环境；
- 任务、结果和用户素材持久化；
- 服务端视频图库或历史记录；
- 服务端断点恢复；
- 任意 ComfyUI workflow 执行；
- 2K 重建、超分或服务端后处理；
- H3 模型训练、微调和模型量化工具链；
- 跨四张 GPU 的单任务 Tensor Parallel；
- 对公网匿名开放；
- 高可用多机集群。

---

## 5. 总体架构

```text
本地客户端
   │
   │ HTTPS REST + SSE + MP4 Stream
   ▼
┌──────────────────────────────────────┐
│ Private API Gateway                  │
│ - 认证与限流                         │
│ - 参数校验                           │
│ - 内存资产仓库                       │
│ - 内存 Job Registry                  │
│ - GPU Scheduler                      │
│ - 结果内存缓冲与 TTL                 │
│ - 日志脱敏                           │
└───────────────┬──────────────────────┘
                │ loopback / one-time token
        ┌───────┼────────┬────────┬────────┐
        ▼       ▼        ▼        ▼
  Comfy Worker0 Worker1  Worker2  Worker3
      A100-0    A100-1   A100-2   A100-3
        │       │        │        │
        └────量化 H3 + 固定 Workflow────┘
                │
                ▼
       MemoryVideoOutput 节点
                │
        MP4 chunks → Gateway RAM
                │
                ▼
           客户端下载
                │
             ACK / TTL
                │
                ▼
              PURGE
```

### 5.1 组件

#### A. Private API Gateway

推荐使用 FastAPI/Starlette 单实例异步服务，负责：

- API Token 认证；
- 请求大小与参数校验；
- 在内存中保存 Job 和资产；
- 维护四个 Worker 状态；
- 任务排队与分配；
- 将外部参数编译为固定 ComfyUI workflow；
- 将 ComfyUI WebSocket 事件转换为 SSE；
- 接收 Worker 产生的 MP4 字节；
- 为客户端提供流式下载；
- ACK、TTL、取消和异常清理。

MVP 使用单 Gateway 进程，不使用 PostgreSQL、SQLite、Redis AOF/RDB 或其他持久化队列。

#### B. In-Memory Job Registry

只存在于 Gateway RAM，保存：

- job_id；
- 临时状态；
- Prompt；
- 参数；
- 匿名资产字节；
- Worker 分配；
- 进度事件环形缓冲；
- 编码后 MP4 字节；
- 内容大小和 SHA-256；
- TTL。

进程退出后所有任务自然丢失。

#### C. GPU Scheduler

- 每个 Worker 对应唯一 GPU；
- 每个 Worker 同时只运行一个任务；
- 默认按空闲优先、FIFO 分配；
- 队列设置全局上限；
- Worker 失败后仅将该任务标记失败，不自动跨 Worker 重放包含敏感资产的任务；
- 可选择由客户端显式重试。

#### D. Headless ComfyUI Workers

四个 ComfyUI 进程仅监听 `127.0.0.1` 不同端口：

```text
GPU 0 → 127.0.0.1:8188
GPU 1 → 127.0.0.1:8189
GPU 2 → 127.0.0.1:8190
GPU 3 → 127.0.0.1:8191
```

Worker 只运行服务端内置 workflow 模板和允许节点。

#### E. 自定义隐私节点

1. `PrivateMemoryAssetLoad`
   - 接收 job-scoped asset token；
   - 从 Gateway 内网接口拉取字节；
   - 直接解码为 ComfyUI 图像/音频/视频对象；
   - 不调用 ComfyUI `/upload/image`；
   - 不创建输入文件。

2. `PrivateVideoStreamOutput`
   - 接收视频帧与音频张量；
   - 通过 PyAV 或 FFmpeg pipe 在内存中编码；
   - 输出 H.264/AAC MP4；
   - 删除非必要 metadata；
   - 以 chunks 推送给 Gateway；
   - 不使用 `SaveVideo`、`PreviewVideo` 或标准输出目录。

3. `PrivateProgressBridge`
   - 将采样进度、VAE 解码进度和编码进度转换为内部事件；
   - 不发送 Prompt、文件名或 workflow 全文。

---

## 6. 数据生命周期

### 6.1 Prompt

```text
客户端 JSON
  → Gateway RAM
  → 固定 workflow 参数
  → ComfyUI Worker RAM
  → 文本编码器 embedding
  → Gateway Prompt 副本立即清除
  → 任务结束后清除 ComfyUI history
```

要求：Prompt 不进入 URL、日志、数据库、文件和错误详情。

### 6.2 输入图片

```text
客户端 PUT 二进制
  → Gateway bytearray/BytesIO
  → SHA-256 内存校验
  → Worker 一次性读取
  → 解码为 tensor
  → 资产原始字节尽早覆盖并释放
```

MVP 不使用默认 multipart `UploadFile`，避免底层大文件自动溢写到临时文件。

### 6.3 中间结果

- latent 位于 GPU VRAM；
- 解码帧和音频位于 Worker RAM/VRAM；
- 不允许保存帧序列；
- 不允许生成预览缩略图；
- ComfyUI 缓存只允许存在于进程内存，任务结束后释放任务引用。

### 6.4 最终 MP4

```text
Worker 编码
  → MP4 chunk
  → Gateway RAM result buffer
  → READY
  → 客户端 HTTPS 流式下载
  → 客户端 ACK
  → buffer best-effort overwrite
  → del / GC
  → PURGED
```

### 6.5 超时清理

建议默认：

- CREATED/UPLOADING：5 分钟未提交则销毁；
- READY：10 分钟未下载完成则销毁；
- FAILED/CANCELLED：状态通知后 30 秒销毁；
- 客户端 ACK：立即销毁；
- Gateway 收到 SIGTERM：拒绝新任务，并取消、清理所有内存任务后退出。

---

## 7. 外部 API

### 7.1 健康检查

`GET /v1/health`

```json
{
  "status": "ok",
  "version": "1.0.0",
  "workers": {
    "total": 4,
    "healthy": 4,
    "busy": 1
  }
}
```

不得返回模型文件路径、服务器用户名、内网拓扑或详细驱动信息。

### 7.2 能力查询

`GET /v1/capabilities`

```json
{
  "modes": ["t2v", "i2v"],
  "resolutions": [
    {"width": 768, "height": 768}
  ],
  "durations_seconds": [5, 10, 15],
  "audio_supported": true,
  "ready_ttl_seconds": 600,
  "server_version": "1.0.0",
  "limits": {
    "max_prompt_utf8_bytes": 32768,
    "max_asset_bytes": 33554432,
    "max_result_bytes": 536870912,
    "max_queue_size": 16,
    "max_owner_submitted_jobs": 8,
    "max_token_running_jobs": 4,
    "max_result_readers": 4
  },
  "result_storage_mode": "memory",
  "api_version": "v1"
}
```

### 7.3 创建任务

`POST /v1/jobs`

客户端通过 HTTPS 连接 Gateway；创建请求直接使用整数 `width`、`height` 字段，当前 v1 仅接受 `768×768`。

服务端要求：

- 校验 `Idempotency-Key`；
- 校验模式、分辨率、时长、step、seed、Prompt 长度；
- 创建匿名资产槽；
- 不立即进入 GPU 队列；
- 仅在 `/submit` 后排队。

### 7.4 上传资产

`PUT /v1/jobs/{job_id}/assets/{asset_id}`

要求：

- 请求体为 `application/octet-stream`；
- 必须有 `Content-Length`；
- 逐块接收并保持内存上限；
- 不使用原始文件名；
- 不将请求体写入代理缓存或临时目录；
- 校验 `X-Content-SHA256`；
- 仅允许创建任务时声明过的 asset_id；
- 上传槽只能成功写入一次，重试需覆盖前先清空旧内存。

### 7.5 提交任务

`POST /v1/jobs/{job_id}/submit`

- 确认所有资产完整；
- 从 CREATED/UPLOADING 转为 QUEUED；
- 生成固定 workflow；
- 不接受 workflow JSON 参数；
- 返回队列位置。

### 7.6 事件订阅

`GET /v1/jobs/{job_id}/events`

SSE 事件类型：

- `state`；
- `queue`；
- `progress`；
- `ready`；
- `error`；
- `purged`；
- `heartbeat`。

事件不得包含 Prompt、输入字节、原始文件名、完整 workflow 或 traceback。

### 7.7 查询任务

`GET /v1/jobs/{job_id}`

- 返回当前状态；
- READY 时返回 size、SHA-256、分辨率、fps、音频信息和 TTL；
- PURGED/EXPIRED 后返回 410 或稳定状态对象；
- 任务访问必须校验用户身份。

### 7.8 下载结果

`GET /v1/jobs/{job_id}/result`

要求：

- 仅 READY 状态允许；
- 返回 `video/mp4`；
- `Cache-Control: no-store`；
- 不返回语义化文件名；
- 每次读取更新内存结果的最后访问时间，但不得无限延长 TTL；
- P0 可从头下载；P1 支持 `Range`；
- 下载接口不得将结果落到 Web Server 临时文件。

### 7.9 ACK 与销毁

`POST /v1/jobs/{job_id}/ack`

- ACK 请求体只接收客户端实际收到的 `size_bytes`；
- 校验 size；SHA-256 由客户端下载时对照响应头验证，不回传到 ACK；
- 校验成功后立即清理；
- ACK 幂等；
- 返回 PURGED；
- ACK 后结果接口返回 410。

### 7.10 取消与主动销毁

`DELETE /v1/jobs/{job_id}`

- QUEUED：从队列移除；
- RUNNING/ENCODING：调用对应 ComfyUI Worker `/interrupt`；
- READY：立即清理 result buffer；
- 已 PURGED：返回 204；
- 清理后删除对应 ComfyUI history 项。

---

## 8. 内部 ComfyUI 集成

### 8.1 调用方式

Gateway 使用 ComfyUI 官方服务端接口：

- `POST /prompt`：提交固定 workflow；
- `GET/WS /ws`：接收状态和进度；
- `POST /interrupt`：取消运行；
- `POST /history`：删除执行历史；
- `POST /free`：按需卸载模型或释放资源；
- `GET /system_stats`：仅用于内部健康检查。

### 8.2 Workflow 策略

服务端代码维护版本化模板：

```text
workflows/
├─ h3_t2v_v1.json
└─ h3_i2v_v1.json
```

Gateway 只允许替换明确字段：

- Prompt；
- width/height；
- frame count/duration；
- seed；
- steps；
- audio flag；
- memory asset token；
- result callback token。

禁止客户端控制：

- 节点 class_type；
- 模型路径；
- 输出目录；
- Python 表达式；
- 任意自定义节点；
- 文件读写节点；
- 网络请求节点；
- Shell/执行节点。

### 8.3 Worker 启动

示例逻辑：

```bash
CUDA_VISIBLE_DEVICES=0 python main.py --disable-auto-launch --listen 127.0.0.1 --port 8188
CUDA_VISIBLE_DEVICES=1 python main.py --disable-auto-launch --listen 127.0.0.1 --port 8189
CUDA_VISIBLE_DEVICES=2 python main.py --disable-auto-launch --listen 127.0.0.1 --port 8190
CUDA_VISIBLE_DEVICES=3 python main.py --disable-auto-launch --listen 127.0.0.1 --port 8191
```

实际生产使用 systemd 或容器编排，并固定：

- ComfyUI commit/tag；
- Python 版本；
- PyTorch/CUDA 版本；
- comfy-kitchen 和量化内核版本；
- 模型 SHA-256；
- workflow 模板版本；
- 自定义节点版本。

### 8.4 Worker 目录权限

- 模型目录：只读；
- 代码目录：只读；
- 持久化 output/input/temp：不可写或不可访问；
- 必要运行时目录：仅允许内存文件系统，且不能作为媒体输出路径；
- `TMPDIR` 指向受控内存目录；
- 禁用 Save/Preview 节点并在 workflow 白名单层阻止使用。

---

## 9. 任务调度

### 9.1 调度规则

- 全局 FIFO；
- 空闲 Worker 优先；
- 每 Worker 并发为 1；
- 全局排队上限建议 16；
- 单用户并发提交上限建议 8；
- 单 Token 运行任务上限建议 4；
- Worker 启动后进行模型预热；
- Worker 健康状态：STARTING、IDLE、BUSY、DEGRADED、OFFLINE。

### 9.2 失败处理

- GPU OOM：中断任务、释放引用、调用 `/free`，将 Worker 标记 DEGRADED，完成健康检查后恢复；
- ComfyUI 进程退出：任务失败并清理，systemd 重启 Worker；
- Gateway 与 Worker WebSocket 断开：先查询 `/history/{prompt_id}`，无法确认时中断并清理；
- 编码失败：不保留部分 MP4，任务标记 ENCODING_FAILED；
- 客户端断开：任务继续至 READY，按 TTL 等待；
- Gateway 重启：所有内存任务丢失，不做恢复。

---

## 10. 内存与容量控制

### 10.1 P0 限制建议

| 项目 | 默认上限 |
|---|---:|
| Prompt UTF-8 长度 | 32KB |
| 单张输入图片 | 32MB |
| 单任务输入资产总量 | 64MB |
| 单任务结果缓冲 | 512MB |
| READY 结果 TTL | 600 秒 |
| 事件环形缓冲 | 1MB/任务 |
| 全局队列长度 | 16 |
| 同时运行任务 | 4 |

P1 支持参考视频后，应重新评估输入资产上限和主机内存预算。

### 10.2 内存水位

Gateway 定义：

- `NORMAL`：可接收新任务；
- `PRESSURE`：拒绝大资产上传，减少 READY TTL；
- `CRITICAL`：拒绝新任务，优先清理最早 READY 结果；
- `EMERGENCY`：取消未运行任务并清理所有非运行数据。

不得通过 swap 缓解内存压力。

### 10.3 清理顺序

1. 结果 buffer best-effort 覆盖；
2. 删除内存对象；
3. 删除事件缓冲；
4. 删除 Prompt 和参数；
5. 删除输入资产；
6. 清除 ComfyUI history；
7. 释放 Python 引用并触发必要 GC；
8. 释放 CUDA 缓存；
9. 将状态标记 PURGED，仅在短时间内保留无内容 tombstone。

备注：`del`、GC 和 `torch.cuda.empty_cache()` 表示逻辑释放，不等同于物理 DRAM/VRAM 安全擦除。该限制符合当前威胁模型。

---

## 11. 隐私与安全需求

### 11.1 网络

- 推荐 Gateway 仅绑定 WireGuard/Tailscale 私网地址；
- ComfyUI Worker 仅绑定 loopback；
- 不直接暴露 8188–8191；
- 使用 HTTPS 或加密 VPN；
- Token 至少 256 bit 随机熵；
- 支持 Token 轮换；
- 所有结果接口鉴权；
- 禁止 URL query 携带 Prompt、Token 和资产信息。

### 11.2 防止意外落盘

| 编号 | 需求 |
|---|---|
| SV-PRIV-001 | 禁止使用 ComfyUI SaveVideo、PreviewVideo、SaveImage、PreviewImage 等持久化或预览节点。 |
| SV-PRIV-002 | 禁止调用默认 `/upload/image` 处理敏感输入。 |
| SV-PRIV-003 | ASGI 上传处理不得使用会溢写磁盘的默认临时文件机制。 |
| SV-PRIV-004 | 反向代理不得缓存请求体或响应体到磁盘；P0 推荐不使用会落盘缓冲的反向代理。 |
| SV-PRIV-005 | 系统 swap 必须关闭，并在启动检查中验证。 |
| SV-PRIV-006 | CPU core dump 必须关闭；systemd 服务设置 `LimitCORE=0`。 |
| SV-PRIV-007 | 不启用 CUDA GPU core dump；启动时检查相关环境变量。 |
| SV-PRIV-008 | 应用日志不得包含请求体、Prompt、文件名、asset bytes、workflow JSON 或结果摘要。 |
| SV-PRIV-009 | ComfyUI history 必须在任务结束、失败和取消后删除。 |
| SV-PRIV-010 | 模型缓存与 Hugging Face 缓存只允许包含模型，不允许放入用户媒体。 |
| SV-PRIV-011 | MP4 编码使用 pipe/BytesIO，不创建中间帧目录或临时 MP4。 |
| SV-PRIV-012 | 服务端不得生成缩略图和浏览器预览。 |

### 11.3 日志与监控

允许的日志字段：

```text
timestamp
service
worker_id
state_transition
duration_ms
queue_depth
error_code
peak_vram_bucket
```

禁止的日志字段：

```text
prompt
negative_prompt
asset bytes
原始文件名
本地路径
完整 workflow
媒体 hash
完整 job_id
视频或音频 metadata
```

推荐：

- 应用日志写入内存环形缓冲；
- 仅保留短期、无内容日志；
- Prometheus 指标只使用聚合标签；
- 不启用请求体 tracing；
- traceback 在进入日志前经过敏感字段清洗；
- 生产错误响应只返回稳定错误码和 trace_id 的短别名。

### 11.4 操作系统加固

- 独立低权限服务用户；
- `NoNewPrivileges=true`；
- 模型和代码目录只读；
- 限制可写路径；
- 禁止 shell 登录；
- `LimitCORE=0`；
- systemd-coredump 设置为不存储；
- 检查 `CUDA_ENABLE_COREDUMP_ON_EXCEPTION` 未开启；
- 关闭 swap；
- 服务端启动失败时不自动降级到磁盘临时文件；
- 定期验证磁盘剩余空间不是因为媒体残留变化。

---

## 12. 输出编码要求

### 12.1 默认格式

- 容器：MP4；
- 视频：H.264；
- 音频：AAC-LC；
- 帧率：24fps；
- 音频：32kHz、双声道；
- Metadata：移除 Prompt、workflow、用户名、服务器路径和自定义 comment；
- HTTP Content-Type：`video/mp4`。

### 12.2 编码实现

推荐优先级：

1. FFmpeg 子进程，视频/音频通过 stdin 或受控 pipe 输入，MP4 通过 stdout 输出；
2. PyAV + `BytesIO`；
3. 不采用需要目标文件路径的编码链路。

如使用流式 MP4，应使用适合非 seekable 输出的 fragmented MP4 配置。实际 FFmpeg 参数在实现阶段通过兼容性测试固定。

### 12.3 结果完整性

- Gateway 在接收编码 chunks 时增量计算 SHA-256；
- READY 前确认编码进程正常退出；
- 客户端下载时返回 size 和 SHA-256；
- 客户端必须验证下载 size 和 SHA-256，ACK 仅回传相同的 `size_bytes`；
- 摘要仅存在于任务 RAM，不写日志。

---

## 13. 状态机

```text
CREATED
  ├─ upload → UPLOADING
  ├─ submit(no asset) → QUEUED
  └─ TTL/cancel → PURGED
UPLOADING
  ├─ verified → CREATED/QUEUED
  ├─ error → FAILED → PURGED
  └─ TTL/cancel → PURGED
QUEUED
  ├─ assigned → RUNNING
  └─ cancel → PURGED
RUNNING
  ├─ inference complete → ENCODING
  ├─ error → FAILED → PURGED
  └─ cancel → CANCELLED → PURGED
ENCODING
  ├─ complete → READY
  ├─ error → FAILED → PURGED
  └─ cancel → CANCELLED → PURGED
READY
  ├─ GET result → DOWNLOADING/READY
  ├─ ACK → PURGED
  ├─ DELETE → PURGED
  └─ TTL → EXPIRED → PURGED
```

Gateway 必须保证状态迁移原子性和幂等性。

---

## 14. 错误码

| 错误码 | HTTP | 条件 |
|---|---:|---|
| AUTH_REQUIRED | 401 | 缺少或无效 Token |
| FORBIDDEN | 403 | Token 无任务访问权 |
| INVALID_ARGUMENT | 422 | 参数超出能力范围 |
| UNSUPPORTED_MEDIA | 415 | 媒体类型或解码失败 |
| ASSET_TOO_LARGE | 413 | 输入超过限制 |
| ASSET_HASH_MISMATCH | 400 | 上传摘要不一致 |
| IDEMPOTENCY_CONFLICT | 409 | 同一 key 对应不同请求 |
| QUEUE_FULL | 429 | 全局队列满 |
| RATE_LIMITED | 429 | 超过请求频率 |
| JOB_NOT_FOUND | 404 | 无此任务或无权限 |
| JOB_NOT_READY | 409 | 尚未 READY |
| JOB_EXPIRED | 410 | 结果已销毁 |
| GPU_OOM | 503 | Worker 显存不足 |
| WORKER_UNAVAILABLE | 503 | 无健康 Worker |
| GENERATION_FAILED | 500 | H3/ComfyUI 推理失败 |
| ENCODING_FAILED | 500 | MP4 编码失败 |
| RESULT_TOO_LARGE | 500 | 结果超过内存上限 |
| INTERNAL_ERROR | 500 | 未分类错误，响应不含敏感详情 |

---

## 15. 可观测性

### 15.1 指标

允许采集：

- `jobs_created_total`；
- `jobs_completed_total`；
- `jobs_failed_total{error_code}`；
- `queue_depth`；
- `worker_busy`；
- `generation_duration_seconds`；
- `encoding_duration_seconds`；
- `result_download_duration_seconds`；
- `result_ttl_expired_total`；
- `gpu_oom_total{worker_id}`；
- `gateway_memory_bytes`；
- `result_buffer_bytes`。

禁止将 Prompt、job_id、用户输入或媒体摘要作为 metrics label。

### 15.2 健康检查

Gateway 定期检查：

- Worker HTTP 可达；
- ComfyUI `/system_stats` 可返回；
- 对应 GPU 可见；
- 固定 workflow 所需节点存在；
- 模型文件和 SHA-256 匹配；
- swap 为 0；
- core dump 限制为 0；
- result buffer 总量未超限；
- 可写持久化媒体目录不存在或不可写。

---

## 16. 推荐服务端代码结构

```text
h3-private-server/
├─ app/
│  ├─ api/
│  │  ├─ health.py
│  │  ├─ jobs.py
│  │  ├─ assets.py
│  │  ├─ events.py
│  │  └─ results.py
│  ├─ core/
│  │  ├─ config.py
│  │  ├─ auth.py
│  │  ├─ job_registry.py
│  │  ├─ scheduler.py
│  │  ├─ memory_store.py
│  │  ├─ lifecycle.py
│  │  └─ redaction.py
│  ├─ comfy/
│  │  ├─ client.py
│  │  ├─ workflow_compiler.py
│  │  ├─ progress_mapper.py
│  │  └─ history_cleaner.py
│  ├─ encoding/
│  │  ├─ ffmpeg_pipe.py
│  │  └─ integrity.py
│  └─ security/
│     ├─ startup_checks.py
│     ├─ limits.py
│     └─ audit.py
├─ custom_nodes/
│  └─ h3_private_nodes/
│     ├─ memory_asset_load.py
│     ├─ memory_video_output.py
│     └─ progress_bridge.py
├─ workflows/
│  ├─ h3_t2v_v1.json
│  └─ h3_i2v_v1.json
├─ deploy/
│  ├─ systemd/
│  ├─ containers/
│  └─ firewall/
└─ tests/
   ├─ contract/
   ├─ privacy/
   ├─ integration/
   ├─ load/
   └─ failure/
```

---

## 17. 部署建议

### 17.1 网络边界

推荐：

```text
客户端 ── WireGuard/Tailscale ── Gateway 私网地址
Gateway ── 127.0.0.1 ── ComfyUI Workers
```

P0 不建议在公网前置可能将请求体写入磁盘缓存的传统代理。必须使用反向代理时，需要：

- 关闭请求/响应磁盘缓冲；
- 关闭访问日志或确保完全脱敏；
- 临时目录位于无 swap 的内存存储；
- 对大请求进行真实落盘验证。

### 17.2 systemd 单元要求

Gateway 和 Worker 服务至少包含：

```text
LimitCORE=0
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
```

实际加固参数需在验证 PyTorch、CUDA、FFmpeg 和模型缓存需求后确定，不能因沙箱配置导致运行时偷偷回退到其他可写目录。

### 17.3 启动前检查

服务启动失败条件：

- 检测到 swap 已启用；
- core dump 未关闭；
- H3 模型 SHA-256 不匹配；
- 必要自定义节点缺失；
- output/input/temp 持久化目录可写且 workflow 可能访问；
- ComfyUI Worker 暴露在非 loopback；
- Gateway 认证未配置；
- 可用主机内存低于安全阈值。

---

## 18. 测试计划

### 18.1 功能测试

- T2V 5/10/15 秒；
- I2V 5/10/15 秒；
- 横屏、竖屏、方形；
- 音频开/关；
- 四 Worker 并发；
- 排队、取消、失败、重试；
- READY 下载、ACK、TTL 销毁。

### 18.2 隐私测试

- 生成前后扫描持久化文件系统新增文件；
- 监控 ComfyUI output/input/temp 目录；
- 检查 journald、应用日志和错误日志；
- 检查 Prompt 是否进入 traceback；
- 检查 ComfyUI `/history` 是否清空；
- 检查服务端是否创建缩略图；
- 检查反向代理是否产生 body temp file；
- 检查 swap 使用量始终为 0；
- 强制进程崩溃，确认无 CPU/GPU core dump；
- 客户端 ACK 后再次获取结果，应返回 410；
- Gateway 重启后，旧 job_id 不应恢复内容。

### 18.3 负载测试

至少覆盖：

- 1、2、4 并发；
- 连续 20 个 5 秒任务；
- 四个 15 秒任务同时运行；
- 多个 READY 结果同时等待下载；
- 慢客户端下载；
- 客户端下载中断；
- 内存水位进入 PRESSURE/CRITICAL。

### 18.4 失败注入

- 杀死单个 ComfyUI Worker；
- 杀死 FFmpeg；
- Gateway 与 Worker WebSocket 断开；
- GPU OOM；
- 客户端取消；
- 客户端断网；
- ACK 重复发送；
- 上传摘要错误；
- READY TTL 到期；
- SIGTERM 优雅退出。

---

## 19. 验收标准

### 19.1 功能验收

- [ ] 4 个 Worker 分别绑定 4 张 A100。
- [ ] T2V 和 I2V 可输出 768p MP4。
- [ ] 可返回队列和生成进度。
- [ ] 可取消 QUEUED/RUNNING/ENCODING 任务。
- [ ] READY 结果可被客户端流式下载。
- [ ] ACK 后状态为 PURGED，结果接口返回 410。
- [ ] TTL 到期后自动 PURGED。
- [ ] Worker 故障不影响其他 Worker 的任务。

### 19.2 Zero-persistence 验收

- [ ] 服务端持久化磁盘不出现输入媒体。
- [ ] 服务端持久化磁盘不出现最终或临时 MP4。
- [ ] 不出现视频帧目录、缩略图或预览文件。
- [ ] Prompt 不出现在应用日志、访问日志和 ComfyUI history 中。
- [ ] swap 已关闭且测试期间使用量为 0。
- [ ] CPU/GPU core dump 未生成。
- [ ] 服务端重启后无法恢复旧任务内容。
- [ ] 所有媒体响应包含 `Cache-Control: no-store`。

### 19.3 安全验收

- [ ] ComfyUI 端口无法从外部网络访问。
- [ ] 未认证请求无法创建、查询或下载任务。
- [ ] 用户不能提交任意 workflow。
- [ ] 用户不能指定服务器文件路径或模型路径。
- [ ] job_id 不构成越权访问凭据。
- [ ] 日志脱敏自动化测试通过。

---

## 20. 里程碑

### M1：Gateway 与协议闭环

- API Token；
- 创建任务；
- 内存资产上传；
- Mock Worker；
- SSE；
- 内存 MP4 下载与 ACK。

### M2：单卡 T2V 集成

- 一个 Headless ComfyUI Worker；
- 固定 T2V workflow；
- 进度映射；
- 自定义内存输出节点；
- Zero-persistence 初步验证。

### M3：I2V 与内存输入

- `PrivateMemoryAssetLoad`；
- 图片格式校验；
- 输入字节早释放；
- Prompt/history 清理；
- 异常路径测试。

### M4：四卡并发

- 四 Worker；
- GPU Scheduler；
- Worker 健康管理；
- 内存水位；
- 并发和 OOM 测试。

### M5：安全加固与发布

- swap/core dump 检查；
- systemd/容器沙箱；
- 日志脱敏；
- 隐私验收；
- 许可证与部署资格确认；
- 与正式客户端端到端验收。

---

## 21. 风险与缓解

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| ComfyUI 原生流程偏向文件输入/输出 | 意外落盘 | 开发内存输入/输出节点；固定 workflow；禁止 Save/Preview |
| ASGI 或反向代理自动将大请求写入临时文件 | 输入素材残留 | 使用原始 octet-stream；自定义流式读取；P0 直接私网连接 Gateway |
| 四 Worker 导致主机 RAM 峰值过高 | OOM 或系统不稳定 | 内存水位、队列限制、单卡单任务、结果大小上限 |
| A100 上量化内核性能不稳定 | 延迟高 | INT8/备用量化路径 A/B；固定可验证版本 |
| 编码器要求 seekable 文件 | 被迫创建临时 MP4 | 使用 FFmpeg fragmented MP4 pipe 或 PyAV BytesIO |
| 客户端未 ACK | 结果长期占内存 | 10 分钟 TTL；内存压力时缩短 TTL |
| Gateway 崩溃 | 任务和结果丢失 | 明确非持久化语义；客户端提示重新生成 |
| 错误日志泄露 Prompt | 内容残留 | 禁止记录请求体；统一异常清洗；隐私回归测试 |
| 管理员实时抓 RAM/VRAM | 运行中内容可见 | 明确不在威胁模型；需要更强保护时更换机密计算平台 |
| H3 许可证地域限制 | 无法合法部署 | 上线前完成许可确认并保留授权依据 |

---

## 22. 开放问题

1. Gateway 使用纯 FastAPI，还是使用 Rust 网关承担上传、下载与内存管理？
2. MP4 采用完整内存缓冲后下载，还是生成时直接向已连接客户端推送 fragmented MP4？
3. READY 结果 TTL 是否固定 10 分钟，还是随内存压力动态缩短？
4. 是否允许保留不含内容的持久化 aggregate metrics？
5. P0 是否需要首尾帧模式？
6. 编码默认由 CPU FFmpeg 完成，还是服务器存在可验证的视频硬件编码能力？
7. 是否需要把最终 MP4 写入 AI 生成标识；该项须结合实际许可证及业务政策确认。

---

## 23. 参考资料

- ComfyUI Server Overview: https://docs.comfy.org/development/comfyui-server/comms_overview
- ComfyUI Server Routes: https://docs.comfy.org/development/comfyui-server/comms_routes
- ComfyUI API Examples: https://docs.comfy.org/development/comfyui-server/api-examples
- MiniMax H3 in ComfyUI: https://docs.comfy.org/tutorials/video/minimax/minimax-h3
- MiniMax H3 Model Card: https://huggingface.co/MiniMaxAI/MiniMax-H3
- MiniMax H3 License: https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE
- Linux tmpfs Documentation: https://www.kernel.org/doc/html/v6.3/filesystems/tmpfs.html
- systemd-coredump: https://www.freedesktop.org/software/systemd/man/systemd-coredump.html
- NVIDIA CUDA-GDB Core Dump Documentation: https://docs.nvidia.com/cuda/cuda-gdb/index.html
