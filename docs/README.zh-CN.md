# H3 Private Video Infra

[English](../README.md)

面向私有网络部署的 MiniMax H3 视频生成服务。项目提供带认证的 HTTPS Gateway、固定且可审计的 ComfyUI workflow、纯内存图片输入、多 GPU 调度、MP4 交付和明确的内容生命周期控制。

> [!WARNING]
> 本项目仍在持续开发，尚未达到生产就绪状态。对真实用户开放前，必须完成部署安全检查、网络加固、日志审计、正式客户端端到端验证和模型许可证复核。

## 主要能力

- 文生视频（T2V）和单图图生视频（I2V）。
- 固定 `768×768` 输出，支持 5、10、15 秒和 24fps。
- 可选生成音频，与 H.264 视频共同编码为 AAC-LC 音轨。
- HTTPS REST API、SSE 进度、Bearer 认证、owner 隔离、幂等、限流和稳定错误码。
- T2V/I2V workflow 固定摘要，并对节点、字段、路径和模型进行严格白名单校验。
- 参考图从 Gateway RAM 通过一次性 loopback capability 传给 Worker；禁用 ComfyUI 文件上传和文件系统图片加载节点。
- FFmpeg 使用匿名 pipe；Worker 不创建帧目录、预览或临时 MP4。
- 四个独立监管的 GPU Worker、全局 FIFO、单 Worker 并发 1，以及队列/owner/Token 配额。
- 基于 cgroup 的主机内存压力控制：`NORMAL`、`PRESSURE`、`CRITICAL`、`EMERGENCY`。
- 最终结果存储由部署决定：默认纯内存，或显式启用的受控短生命周期磁盘缓存。

模型权重、ComfyUI checkout、虚拟环境、凭据、生成媒体和运行状态均不会提交到本仓库。

## 架构

```text
远程客户端
    │ HTTPS：JSON / SSE / 图片原始字节 / MP4 字节
    ▼
FastAPI Gateway（单进程）
    ├── 认证、归属隔离、限流
    ├── 内存 Job Registry 与全局 FIFO
    ├── 内存资产生命周期
    └── 内存或受控磁盘最终结果存储
             │ 仅 loopback
             ├── Worker 0 ── GPU 0 ── ComfyUI :8188
             ├── Worker 1 ── GPU 1 ── ComfyUI :8189
             ├── Worker 2 ── GPU 2 ── ComfyUI :8190
             └── Worker 3 ── GPU 3 ── ComfyUI :8191
                    │
                    └── 私有进度、内存资产和视频输出节点
                              └── FFmpeg 匿名管道
```

Gateway 是唯一面向客户端的服务。ComfyUI、资产 broker 和结果 callback 必须保持 loopback 绑定。

## 支持的 API 参数

| 能力 | 支持值 |
|---|---|
| 模式 | `t2v`、单图 `i2v` |
| 分辨率 | `768×768` |
| 时长 | `5`、`10`、`15` 秒 |
| 帧率 | 24fps |
| 音频 | 开启或关闭 |
| 结果 | H.264/AAC-LC MP4 |
| 进度 | 轮询与 SSE |
| 下载 | 从 byte zero 返回完整结果；暂不支持 Range |
| 结果生命周期 | ACK、DELETE、硬 TTL、失败、取消或 shutdown |

客户端应通过 `GET /v1/capabilities` 获取当前服务实际启用的模式和限制，不要硬编码服务端假设。

## 环境要求

开发与自动化测试：

- Python `3.13`
- 媒体集成测试需要 FFmpeg 和 ffprobe

当前经过验证的真实生成主机使用：

- 4× NVIDIA A100 40GB
- NVIDIA r560 与 CUDA 12.6 compatibility 路径
- H3 FP8 模型 profile
- 至少 384GiB cgroup-aware 有效主机内存
- ComfyUI、PyTorch、workflow、模型大小和 SHA-256 必须与 [`deploy/m2/runtime.lock.json`](../deploy/m2/runtime.lock.json) 完全匹配

这些参数描述当前实测基线，不代表通用最低硬件要求。launcher 不会自动下载模型或软件包，也不会静默切换到其他运行时 profile。

## 安装与测试

```bash
git clone https://github.com/jackie-cqz/h3-private-video-infra.git
cd h3-private-video-infra

python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest
```

## 凭据

Gateway 从受保护文件读取凭据，建议放在 tmpfs 或由服务管理器挂载的 credential 目录中。该文件不得提交到仓库。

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

生成 secret：

```bash
python3.13 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

客户端 Bearer 值为 `h3p.<kid>.<secret>`。凭据文件只保存 `secret` 字段，不保存拼接后的 Bearer 值。服务端拒绝通过普通环境变量传入明文 Token。

## 启动开发 Gateway

默认 backend 是确定性的 Mock Worker，适合 API 和客户端联调，不需要 GPU。

准备权限为 `0600` 的凭据文件和 TLS 证书后执行：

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

外部客户端协议只允许 HTTPS。证书必须覆盖 Gateway 的 DNS 名或 IP，客户端必须校验受信任 CA。普通 HTTP 仅用于进程内测试。

## 启动 GPU 服务

按照[单卡运行时指南](../deploy/m2/README.md)准备固定版本的 ComfyUI checkout、隐私补丁、Python 环境和模型文件。启动固定四 Worker 拓扑：

```bash
H3_M4_PROFILE=compatibility_fp8 bash deploy/m4/start_workers.sh
```

然后启动使用相同 FP8 profile 的 Gateway：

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

监听 `0.0.0.0` 不代表服务可以安全暴露到公网。必须通过主机防火墙或受信任反向代理把它限制在经过审查的私有网络。拓扑、恢复和内存压力配置见[四卡部署指南](../deploy/m4/README.md)。

## 客户端使用

公共协议见[客户端 API 文档](../H3_Private_Server_CLIENT_API.md)。结果接口返回标准 MP4 字节，客户端不需要额外部署媒体接收服务。

仓库提供了简易 HTTPS T2V 客户端。将完整 Bearer Token 写入权限为 `0600` 的 `/dev/shm/h3-private-client-token`，然后执行：

```bash
.venv/bin/python scripts/generate_from_service.py \
  --base-url https://gateway.example.internal:8000 \
  --ca-file /path/to/private-ca.pem \
  --duration 5 \
  --steps 20
```

不提供位置参数时，客户端会交互式读取 Prompt，避免 Prompt 进入 shell history。客户端会下载 MP4、校验 size 和 SHA-256、写入本机私有目录，然后 ACK 服务端结果。

I2V 调用流程：

1. 创建 `i2v` 任务。
2. 从响应中读取服务端生成的 `asset_id`。
3. 携带长度和 SHA-256 header 上传 PNG、JPEG 或 WebP 原始字节。
4. 使用空请求体提交任务。
5. 轮询或通过 SSE 等待结果就绪。
6. 下载并校验 MP4。
7. 使用 `size_bytes` 和 `sha256` 发送 ACK。

不要把图片放进 JSON、Base64、multipart 或服务器文件路径中。

## 结果存储与隐私

### 内存模式

`memory` 是默认模式。输入、Prompt、中间数据和最终 MP4 都保存在应用管理的 RAM/VRAM 中。ACK、DELETE、TTL 到期、失败、取消和 shutdown 会触发 best-effort 覆盖与引用释放。应用不会在该模式下创建最终媒体文件。

这不是对物理不可恢复性的绝对保证。严格的 Zero-persistence 部署还必须禁用 swap 和 core dump、控制管理员权限、审计日志并执行生产启动检查。

### 持久模式

`persistent` 只允许最终编码 MP4 进入管理员创建的专用结果目录。输入、Prompt、latent、帧和中间音频仍走内存链路。存储使用随机 0600 文件、不可覆盖的原子发布、容量限制、最小剩余空间检查和生命周期删除。

该模式是短生命周期结果缓存，不是图库、归档或重启恢复机制，也不能声明 Zero-persistence。

## 安全边界

- 任务相关 API 必须通过认证并匹配 owner。
- 未知任务和跨 owner 访问返回相同的 not-found 响应。
- 拒绝任意 ComfyUI graph、外部路径、Shell 节点和通用网络节点。
- 生产模式拒绝 Mock Worker、多 ASGI worker、debug/access log 和缺失凭据。
- 日志采用允许字段列表，不记录 Prompt、媒体、完整 job ID、hash、路径或 workflow 正文。
- Worker 只监听 loopback，并禁用预览、API 节点、默认上传和持久化 SQLite。
- 失败任务不会自动在其他 GPU 上重放。

这些控制不等于安全认证。部署前应审查[产品需求](../H3_Private_Server_PRD.md)、[优先级计划](../H3_Private_Server_PRIORITY_PLAN.md)和[实施证据](../H3_Private_Server_PROGRESS.md)。

## 仓库结构

```text
app/                Gateway、调度、Worker、存储和安全代码
custom_nodes/       审计过的 ComfyUI 私有节点
deploy/             运行时锁、launcher、补丁和部署检查
h3_private_runtime/ 复制到 Worker tmpfs 的最小运行时
scripts/            客户端与真实主机验证命令
tests/              unit、contract、privacy 和 failure 测试
workflows/          固定摘要的 T2V/I2V workflow
```

## 文档

- [客户端 API](../H3_Private_Server_CLIENT_API.md)
- [产品需求文档](../H3_Private_Server_PRD.md)
- [优先级计划](../H3_Private_Server_PRIORITY_PLAN.md)
- [进度与验证证据](../H3_Private_Server_PROGRESS.md)
- [前置检查记录](../H3_Private_Server_P0_PREFLIGHT.md)
- [单卡运行时指南](../deploy/m2/README.md)
- [四卡部署指南](../deploy/m4/README.md)

## 许可证

仓库不包含模型权重。下载、运行或提供 MiniMax H3 服务前，请独立审查模型许可证、Acceptable Use Policy、地域限制、部署主体和 Hosted Service 义务。

本仓库当前尚未包含代码 `LICENSE` 文件。在明确加入许可证前，公开可见不代表已经授予复制、修改或再分发代码的权利。
