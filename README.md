# H3 Private Video Infra

面向私有网络部署的 MiniMax H3 视频生成基础设施。项目提供 FastAPI Gateway、固定白名单 ComfyUI workflow、单图 I2V 内存输入、四卡调度、流式 MP4 返回，以及可审计的内容生命周期清理。

> [!IMPORTANT]
> 当前完成 M1～M4，正在进入 M5 安全加固与正式发布验收，状态仍是 **NOT_READY**。不要在完成 swap/core dump、网络边界、日志审计、正式客户端和许可证 Gate 之前直接作为公网生产服务使用。

## 核心能力

- T2V 与单图 I2V，固定 `768×768`，支持 5/10/15 秒、24fps 和可选音频。
- HTTPS REST API、SSE 进度、Bearer Token、owner 隔离、幂等创建、限流与稳定错误码。
- 固定摘要的 T2V/I2V workflow，只允许替换 Prompt、时长、步数、seed 等受控字段；拒绝任意节点图、路径、Shell、表达式和外部网络节点。
- I2V 参考图通过一次性 loopback capability 从 Gateway RAM 交给 Worker，不调用 ComfyUI 文件上传或默认图片加载节点。
- 最终 H.264/AAC-LC MP4 通过匿名 pipe 编码；默认在 Gateway 内存中等待客户端下载并 ACK。
- 四个独立 Worker 固定绑定 GPU0～3，使用全局 FIFO、单 Worker 并发 1、队列/owner/Token 配额及故障隔离。
- cgroup-aware 四级内存压力策略：`NORMAL / PRESSURE / CRITICAL / EMERGENCY`。
- 最终结果支持部署级 `memory`（默认）或 `persistent` 受控缓存；客户端不能选择服务器路径或存储模式。

模型权重、ComfyUI 运行时、虚拟环境、凭据、生成视频和运行状态均不进入 Git 仓库。

## 当前进度

| 里程碑 | 状态 | 内容 |
|---|---|---|
| M1 | DONE | Gateway、认证、任务状态机、上传、SSE、下载、ACK/TTL 和 Mock Worker |
| M2 | DONE | 单卡 T2V、私有节点、内存编码、运行时锁定、真实 A100 验证 |
| M3 | DONE | 单图 I2V、一次性内存资产链路、异常与取消清理 |
| M4 | DONE | 四卡拓扑、全局 FIFO、配额、故障恢复、内存水位与负载验证 |
| M5 | NOT STARTED | 生产安全加固、22 项验收、正式客户端 E2E、运维与许可证 Gate |

详细证据见 [开发进度](./H3_Private_Server_PROGRESS.md)，实施顺序见 [优先级计划](./H3_Private_Server_PRIORITY_PLAN.md)。

## 架构

```text
Remote client
    │ HTTPS: JSON / SSE / raw image bytes / MP4 bytes
    ▼
FastAPI Gateway (single process)
    ├── Auth + owner isolation + rate limits
    ├── RAM Job Registry + global FIFO
    ├── in-memory asset/result lifecycle
    └── optional controlled final-MP4 disk cache
             │ loopback only
             ├── Worker 0 ── GPU 0 ── ComfyUI :8188
             ├── Worker 1 ── GPU 1 ── ComfyUI :8189
             ├── Worker 2 ── GPU 2 ── ComfyUI :8190
             └── Worker 3 ── GPU 3 ── ComfyUI :8191
                    │
                    └── private progress / memory asset / video output nodes
                              └── anonymous FFmpeg pipes
```

Gateway 是唯一面向客户端的服务。ComfyUI、资产 broker 和结果 callback 均只监听 loopback，不应暴露到局域网或公网。

## 环境要求

开发与自动化测试：

- Python `3.13`
- FFmpeg/ffprobe（媒体集成测试需要）

当前经过验证的真实生成环境：

- 4× NVIDIA A100 40GB
- NVIDIA r560 / CUDA 12.6 compatibility
- FP8 H3 模型 profile
- 至少 384GiB cgroup-aware 有效主机内存
- ComfyUI、PyTorch、workflow、模型大小与 SHA-256 必须匹配 [`deploy/m2/runtime.lock.json`](./deploy/m2/runtime.lock.json)

这不是最低硬件承诺；它只是当前经过实测的基线。INT8/r580 仍是条件性优化，不是首次跑通的必需项。

## 获取代码与运行测试

```bash
git clone https://github.com/jackie-cqz/h3-private-video-infra.git
cd h3-private-video-infra

python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest
```

## 开发模式：Mock Gateway

Mock backend 不需要 GPU，适合客户端契约联调。先在受保护路径创建权限为 `0600` 的凭据文件：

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

客户端使用的完整 Token 是 `h3p.<kid>.<secret>`。服务端文件只保存上面展示的 `secret` 字段，不保存拼接后的 Bearer 值。

准备 TLS 证书后启动 Gateway：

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

除进程内测试外，客户端协议只允许 HTTPS。证书必须覆盖 Gateway 的 DNS 名或 IP，客户端必须验证受信任 CA；不要使用 `verify=False`。

## 真实四卡服务

模型和 ComfyUI 运行时不会自动下载。先按 [M2 运行时指南](./deploy/m2/README.md) 放置并校验模型，再启动四个固定 Worker：

```bash
H3_M4_PROFILE=compatibility_fp8 bash deploy/m4/start_workers.sh
```

配置同一 FP8 profile 的 Gateway：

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

`0.0.0.0` 只表示监听所有本机接口；仍必须通过私网地址、防火墙或受审反向代理限制访问。四卡绑定、故障恢复和内存水位配置见 [M4 部署指南](./deploy/m4/README.md)。

## 客户端调用

完整协议见 [客户端 API 文档](./H3_Private_Server_CLIENT_API.md)。服务端返回的是标准 MP4 原始字节，客户端不需要额外的媒体接收服务。

仓库内含一个简易 HTTPS T2V 客户端。将完整 Bearer Token 写入权限为 `0600` 的 `/dev/shm/h3-private-client-token`，然后执行：

```bash
.venv/bin/python scripts/generate_from_service.py \
  --base-url https://gateway.example.internal:8000 \
  --ca-file /path/to/private-ca.pem \
  --duration 5 \
  --steps 20
```

不传位置参数时，程序会交互式读取 Prompt，避免它出现在 shell history。客户端下载 MP4、校验 size/SHA-256、写入本机私有输出目录后发送 ACK；服务端随后清理结果。

I2V 的调用顺序是：创建任务 → 取得服务端生成的 `asset_id` → 上传原始 PNG/JPEG/WebP 字节 → submit → 下载与校验 → ACK。参考图不要放在 JSON、Base64、multipart 或服务器路径中。

## 结果存储与隐私边界

### `memory`（默认）

输入、Prompt、中间数据和最终 MP4 均只由应用保存在 RAM/VRAM；ACK、DELETE、TTL、失败、取消或 shutdown 后执行 best-effort 覆盖和引用释放。该模式不会由应用创建最终媒体文件。

这不是“物理不可取证”的绝对承诺。严格 Zero-persistence 还依赖禁用 swap/core dump、限制管理员权限、审计所有日志源和完成 M5 生产启动检查。

### `persistent`

只有最终编码 MP4 可以进入管理员预建的专用目录；输入、Prompt、latent、帧和音频中间数据仍保持内存链路。该目录使用随机 0600 文件、原子发布、配额和最小剩余空间检查，并在 ACK/TTL/DELETE/失败/取消/shutdown/下次启动时清理。

它是短生命周期结果缓存，不是图库、归档或重启恢复机制，也不能声明 Zero-persistence。详细配置见 [优先级计划中的 M2-08](./H3_Private_Server_PRIORITY_PLAN.md)。

## 安全设计摘要

- Token 不允许通过 query、cookie、命令行或普通环境变量传入服务端。
- 未知 job 与跨 owner 访问统一返回 404，避免对象枚举。
- 日志采用允许字段列表，不记录 Prompt、媒体、完整 job ID、SHA、路径或 workflow。
- 生产模式拒绝 Mock backend、多 ASGI worker、debug/access log 和缺失凭据。
- Worker 固定 loopback，禁用 ComfyUI 默认上传、预览、API 节点和持久化 SQLite。
- 生成任务不会在故障后自动转移或重放到其他 GPU。

这些是工程控制而不是完整安全认证。最终威胁模型、验收条目和剩余风险以 [PRD](./H3_Private_Server_PRD.md) 与 [进度文档](./H3_Private_Server_PROGRESS.md) 为准。

## 目录结构

```text
app/                Gateway、调度、Worker、存储与安全实现
custom_nodes/       三个审计过的 ComfyUI 私有节点
deploy/m2/          单卡运行时锁、校验器、隐私补丁与 launcher
deploy/m4/          四卡拓扑、内存 profile 与 supervisor
h3_private_runtime/ Worker tmpfs 中使用的最小私有运行时
scripts/            客户端及真实 M2/M3/M4 验证入口
tests/              unit、contract、privacy 与 failure 测试
workflows/          固定摘要的 T2V/I2V workflow
```

## 文档

- [客户端 API](./H3_Private_Server_CLIENT_API.md)
- [产品需求文档](./H3_Private_Server_PRD.md)
- [P0 优先级计划](./H3_Private_Server_PRIORITY_PLAN.md)
- [开发进度与验收证据](./H3_Private_Server_PROGRESS.md)
- [P0 前置检查](./H3_Private_Server_P0_PREFLIGHT.md)
- [M2 单卡运行时](./deploy/m2/README.md)
- [M4 四卡部署](./deploy/m4/README.md)

## 许可证

模型权重不包含在本仓库中。下载、运行或对外提供 MiniMax H3 前，请独立审查其模型许可证、Acceptable Use Policy、地域、主体及 Hosted Service 要求。

本仓库当前尚未包含代码 `LICENSE` 文件。在明确选择并加入代码许可证前，公开可见不等同于已授予复制、修改或再分发许可。
