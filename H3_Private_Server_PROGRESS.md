# H3 私有视频生成服务端——开发进度

> 文档版本：v1.13  
> 文档状态：Active  
> 建立日期：2026-08-12  
> 最后更新：2026-08-14  
> 需求基线：[H3_Private_Server_PRD.md](./H3_Private_Server_PRD.md) v1.0 Draft + `PLAN-CHG-002` / `DEC-021`  
> 优先级计划：[H3_Private_Server_PRIORITY_PLAN.md](./H3_Private_Server_PRIORITY_PLAN.md) v1.5 Draft  
> 当前阶段：M4 四卡并发 `DONE — 5/5`；下一阶段 M5 安全加固与发布  
> MVP 发布状态：`NOT_READY`

---

## 1. 使用说明

本文档记录已经发生的开发事实、验证证据、决策、风险和阻塞。产品范围及优先级以 PRD 和优先级计划为准；最终 MP4 存储介质这一处由用户批准的 `PLAN-CHG-002` / `DEC-021` 补充并部分取代 PRD v1.0，待后续同步 PRD v1.1。

### 1.1 状态定义

| 状态 | 含义 |
|---|---|
| `NOT_STARTED` | 尚未开始 |
| `IN_PROGRESS` | 已有负责人，正在实施 |
| `BLOCKED` | 因明确外部条件无法继续，且已记录解除条件 |
| `IN_REVIEW` | 实现已提交，正在评审或等待验证 |
| `DONE` | 满足优先级计划中的完整完成定义，并有证据 |
| `DEFERRED` | 经记录后延期，不计入当前范围 |
| `CANCELLED` | 经记录后取消，不计入当前范围 |

测试状态使用：`NOT_RUN`、`RUNNING`、`PASS`、`FAIL`、`BLOCKED`。

### 1.2 进度计算

- 产品实现进度 = `DONE 的 M1～M5 任务数 / 当前纳入范围的 M1～M5 任务数`。
- P0 前置进度单独计算，不混入产品实现进度。
- P1 backlog 不计入 MVP 进度。
- `DEFERRED`、`CANCELLED` 不进入分母，但必须在变更日志说明范围变化。
- 任务数进度只是辅助指标；里程碑退出条件和发布 Gate 才是完成依据。
- 创建计划或进度文档不计为产品代码、测试或部署进度。

## 2. 总览仪表盘

| 指标 | 当前值 | 说明 |
|---|---:|---|
| 产品实现 | `IN_PROGRESS — 28/35 (80.0%)` | M1 10 项 + M2 8 项 + M3 5 项 + M4 5 项完成；M5 尚未完成 |
| P0 前置 | `DONE — 3/3 (100%)` | PRE-01～PRE-03；不计入产品实现进度 |
| 当前阶段 | `M4 DONE — 5/5` | 四 Worker 拓扑、调度、故障隔离、水位及持续负载矩阵完成；下一阶段 M5 |
| 已实现 Worker | `4/4 qualified Comfy + 4 Mock` | GPU0～3 分别绑定 `comfy-worker-0～3`，loopback 端口 8188～8191；每 Worker 并发 1 |
| 已实现外部 API 类别 | `10/10` | health、capabilities、create、upload、submit、events、query、result、ack、delete |
| P0 发布 Gate | `11/18` | P0-G02～G07、G09～G13 已关闭；其余 Gate 按 M5 推进 |
| PRD 验收 | `0/22` | 功能 0/8、隐私 0/8、安全 0/6 |
| 已确认工程阻塞 | `0` | M2 的模型与驱动阻塞均已关闭；M3 无新增 blocker |
| 未关闭聚合门禁 | `4/5` | RG-02 已关闭；其余含 `OPEN` 与 `PARTIAL`，见第 8.2 节 |
| 待决事项 | `2` | DEC-009、DEC-012；DEC-017 已由 M4-04 关闭 |
| 开放风险 | `8 open + 2 mitigated + 1 accepted residual` | R-03 经 M4-05 持续负载缓解；persistent profile 的 R-11 仍开放，见第 7 节 |
| 最近有效产品测试 | `API-V1-002 — PASS (320/320)` | HTTPS 客户端契约、capabilities 字段、768×768 单分辨率、size-only ACK 与既有生命周期完成全仓回归；真实 GPU 资格仍沿用 M4-LOAD-E2E-001；2026-08-14 |
| 项目负责人 | `TBD` | 尚未分配；M2-08 由 Codex 完成 |
| 最近前置验证 | `2026-08-13` | FP8 四模型 SHA、完整 runtime verifier、真实 A100 T2V 与 FFmpeg/ffprobe |
| 目标发布日期 | `TBD` | 待 M5 安全、验收、部署、客户端和许可证发布门禁确认 |

## 3. 当前基线与下一步

### 3.1 仓库基线

截至 2026-08-14 M4-05 实施后：

- 已存在 PRD、优先级计划、[P0 前置工作记录](./H3_Private_Server_P0_PREFLIGHT.md)、Gateway 应用代码、锁定依赖和自动化测试；
- M1 已实现单进程 FastAPI Gateway、内存 Job/asset/result/event 生命周期、认证/轮换/限流、4 个进程内 Mock Worker 和 10 类外部 API；
- 已增加单卡 ComfyUI 执行链、固定摘要的 T2V workflow、严格节点/字段白名单、私有进度/输出节点、loopback callback broker、匿名 FFmpeg pipe、Gateway 生命周期和生产 fail-closed verifier；
- 已锁定 ComfyUI v0.32.0 源码、两套 runtime profile、四个 FP8 所需模型尺寸/SHA、隐私补丁和私有 runtime 文件；M2-08 开始前完整自动化回归为 228/228 PASS；完成后的严格模式全量回归为 261/261 PASS；
- FP8 diffusion 已从 `hf-mirror` 获取，并按固定 Hugging Face revision、字节数和 SHA-256 验证；完整 `compatibility_fp8` verifier PASS；
- GPU0 上 Headless Comfy loopback、真实模型加载/预热及固定 T2V workflow 已通过；覆盖 5/10/15 秒、横/竖/方形、音频开关、H.264/AAC-LC、下载/ACK、取消和结果超限；
- 20-step 质量抽帧人工 sanity check 正常；真实执行在 `memory` profile 验证了 size/SHA、`no-store`、无 Range、持久盘清单不变和 Worker RAM I/O 清空；M2-01～M2-07 已完成，且这些单卡证据不替代 M3/M4/M5 或 PRD 的 22 项最终验收；
- M2-08 已完成部署级 `memory`（默认）/`persistent` 结果后端：只允许最终编码 MP4 进入受控结果目录，输入、Prompt、workflow、latent、帧、音频中间数据和预览继续仅驻 RAM/VRAM；客户端不能选择模式或路径。专用 I/O 执行器、原子不覆盖发布、目录同步、配额/min-free、模式/目录安全检查和失败可重试生命周期经组件/契约/故障注入验证。该项是对 PRD v1.0 的明确范围变更，只有 `memory` profile 可声明 Zero-persistence；真实 H3 编码资格沿用 M2-E2E-002，本轮未重复执行 GPU 矩阵。
- M3 已完成单图 I2V：Gateway 将已校验图片 bytearray 所有权转移给一次性、job/run/worker/`input_image` 角色绑定的 loopback capability；Worker 的 `PrivateMemoryAssetLoad` 仅接受 PNG/JPEG/WebP 并直接解码为内存 tensor，成功、解码失败、取消及终态均擦除原始字节；不使用 ComfyUI `/upload/image`、`LoadImage`、路径或预览。
- 已固定并锁定官方来源摘要与私有摘要的 I2V workflow，compiler 只允许首帧图片和既定 H3 节点/字段；真实 A100 FP8 覆盖 5/10/15 秒、横/竖/方、音频开关、运行中取消、size/SHA、ffprobe、下载/ACK→410，并在 `memory` profile 验证持久文件清单及 Worker RAM I/O 清理。M3 证据不替代 M4/M5 或 PRD 22 项最终验收。
- M4-01 已建立四进程部署编排与 Gateway `ComfyExecutorPool`：`comfy-worker-0～3` 分别固定绑定 GPU0～3、`127.0.0.1:8188～8191` 和各自 `/dev/shm/h3-private-workerN`；启动门禁验证主机 GPU 索引、进程 PID/环境、端口、节点能力与单 GPU 可见性，任一不一致均 fail closed。
- 真实四卡启动、Gateway health `4/4`、四任务同时准入和每卡一次 768×768、5 秒、1-step T2V 预热均 PASS；四个结果仅在 RAM 下载、校验和 ACK，持久文件差分及四个 Worker RAM I/O 清理 PASS。该真实媒体证据完成 M4-01；M4-02 的调度语义由独立确定性并发/契约测试验证。
- M4-02 已完成一个 Gateway 进程内、由四个 Worker actor 共享的严格全局 FIFO；每个 actor 同时最多持有一个任务，等待队列上限16、同一 owner 的 queued+running 上限8、同一 Token 的 running 上限4。队首 Token 达上限时不允许后续任务绕行，已认领任务不会自动跨 Worker 重放。
- 调度器在 submit/dequeue/cancel/release/snapshot 路径重算内容安全的不变量，计数或 Worker 占用一旦漂移即 fail closed；并发测试证明4个运行+16个等待后拒绝第17个等待任务、owner第9个已提交任务被拒、重复 submit 不重复占配额且所有任务只分配一次。M4-02 是调度组件资格，不替代 M4-03 故障隔离或 M4-05 真实持续负载。
- M4-03 已将每个 Worker actor 设为独立故障域：未分类执行异常只终止当前任务为 `WORKER_UNAVAILABLE`，隔离精确槽位且不重放；其他 Worker 继续领取队列任务。故障槽即使执行器暂时报 `IDLE` 也不能自行解除隔离，只有完成 interrupt/queue/history/free 清场、固定私有节点预检和单 GPU 健康检查后才能显式恢复。
- 四进程 Supervisor 现只重启退出的固定 GPU/端口/tmpfs 槽，不再因单进程退出而终止其余三个 Worker；重启前仅清理该槽经过白名单验证的 tmpfs 内容，随后重新验证同槽 PID、环境、节点和 loopback endpoint。脱敏 Comfy 补丁只公开稳定 `H3_PRIVATE_GPU_OOM` 类别，Gateway 映射为 `GPU_OOM`，异常文本、路径与 traceback 仍被丢弃。
- M4-FAIL-001 以实际 shell Supervisor 子进程和确定性 Worker/Registry 故障注入覆盖单槽退出、GPU OOM、WebSocket 断开、编码失败、无跨 Worker 影响、无自动 replay 与健康门控恢复；M4-ALL-003 为 302/302 PASS，更新后的 `compatibility_fp8` source/model/runtime verifier 在目标 GPU0 单卡边界通过。真实四卡长时故障/负载组合仍归 M4-05，不由本组件 Gate 代替。
- M4-04 已实现 cgroup-aware、明确排除 swap 的主机内存控制器，并冻结 DEC-017：有效内存最低 384GiB；可用内存 `≤160/96/64GiB` 分别进入 PRESSURE/CRITICAL/EMERGENCY；恢复需越过 16GiB 滞回并连续 3 个 2 秒采样，每次只回落一级。目标机只读实测为 503.56GiB effective、约490GiB available，当前 NORMAL；结合 M2/M3 单 Worker 峰值约49.6GiB及 M4-01 四卡同时预热，保留了明确安全余量。
- PRESSURE 拒绝超过 8MiB 的新资产并把现有及新 READY hard TTL 单向收紧至120秒；CRITICAL 进一步拒绝 create/submit并每个采样周期优先清理一个最早 READY；EMERGENCY 进一步取消 QUEUED 并清理所有非运行内容。RUNNING/ENCODING 不会仅因主机水位被取消；采样失败按 EMERGENCY fail closed，清理失败保留句柄并在后续周期重试。`/v1/health` 只公开等级，不公开精确容量。
- M4-MEM-001 以真实 Registry/Scheduler/API 和可注入采样覆盖精确阈值、滞回、无抖动恢复、资产/任务准入、TTL 不延长、最早 READY、全非运行清理、运行任务保护、cgroup 限额和采样失败；18/18 PASS。
- M4-05 的确定性控制面矩阵在同一四槽 Scheduler 生命周期内覆盖1/2/4并发、连续20任务、27个READY累积、无重复分配，并结合既有四级水位和Worker/OOM/WS/编码/Supervisor失败注入；慢读、中断reader后从byte 0重下和ACK清理由真实Registry验证。
- M4-05 真实目标矩阵完成四个768×768、15秒、1-step H3任务：四个物理A100 PID/UUID独立绑定，4个结果全部READY后再下载；530.492秒完成，结果1,740,642/2,754,878/1,335,865/3,172,195 bytes，慢读、中断重下、H.264/24fps ffprobe、size/SHA、ACK→410、持久盘差分和四Worker RAM I/O清理全部PASS。最小有效可用内存354.61GiB，聚合GPU峰值106,762MiB、Worker RSS峰值143,560MiB，全程NORMAL。
- M4-05 发现并修复了真实绑卡门禁缺陷：ComfyUI `--cuda-device 0` 会覆盖父进程的 `CUDA_VISIBLE_DEVICES`，使四进程物理聚到GPU0；launcher现传入实际槽位，readiness新增NVIDIA compute PID→GPU UUID核验。修复后四个PID分别落在GPU0～3，错误聚卡会fail closed。

P0 前置结论：

- 已验证 4×NVIDIA A100-SXM4-40GB、约 503.56GiB RAM 和目标主机基础环境；
- 已完成基于中国大陆部署/主体、私人研究/内部使用的许可证初审；
- 已冻结 FastAPI/Starlette 单进程 Gateway、结果缓冲后下载、TTL、CPU FFmpeg 和 M1 状态机语义；
- 前置工作 `DONE` 只表示调查和决策交付完成，不表示生产环境已合规或真实模型已可运行。

### 3.2 建议立即执行

1. 启动 M5-01/M5-02：完成日志脱敏全量审计，并将swap、core dump、模型SHA、节点、目录权限、绑定地址、认证和主机内存八类条件纳入生产fail-closed启动检查。
2. 完成M5-03生产网络/权限部署和M5-04的`memory` 22项正式验收；`persistent`另走受控写入与删除生命周期矩阵。
3. 将当前模型目录从高占用 HDD 迁移到受控只读 NVMe，以降低约7分钟四Worker并行摘要校验、约219～223秒单任务模型冷初始化及吞吐波动；该项不再阻塞M4功能Gate，但影响生产性能。
4. 若生产启用 `persistent`，用目标加密卷复核容量、时延和故障语义。
5. 完成正式客户端E2E、运维演练和M5-07许可证最终签署；发布前关闭swap并验证私网边界。

### 3.3 前置核查发现

这些事项已有明确后续里程碑；当前没有已确认工程 blocker。

| Finding | 当前事实 | 归属 | 状态 |
|---|---|---|---|
| PF-01 | 2GiB swap 已启用且正在使用 | M5-02/M5-03 | `OPEN` |
| PF-02 | `/mnt/data2` 为约 9.1TB 机械盘，当前约 94% 已用、约 594GB 可用；容量足够 M2，但冷加载慢，生产模型卷仍建议迁移 NVMe | M4/M5 | `RESOLVED_FOR_M2` |
| PF-03 | 当前 r560/CUDA 12.6 已通过 FP8 runtime tensor smoke，并被 DEC-019 选为首次跑通基线；INT8 cu130 需要 r580+，但已延期为条件性优化 | M2-01 | `RESOLVED_FOR_FP8` |
| PF-04 | ComfyUI/runtime/workflow/隐私补丁与四个 FP8 模型均已锁定并通过完整 verifier；INT8 diffusion 按 DEC-019 暂不要求 | M2-01 | `RESOLVED_FOR_FP8` |
| PF-05 | Tailscale 客户端存在，但实际 VPN 连接和最终网络边界未验证 | M5-03 | `OPEN` |
| PF-06 | FFmpeg 4.2.7、H.264/AAC-LC/fMP4 参数与匿名 pipe 已锁定；合成与真实 H3 5/10/15 秒媒体均通过 ffprobe | M2-05/M4-05 | `RESOLVED_FOR_M2` |

## 4. 里程碑进度

| 里程碑 | 状态 | 任务进度 | 退出条件摘要 |
|---|---|---:|---|
| M1 Gateway 与协议闭环 | `DONE` | 10/10 | 94 项自动化测试通过；认证、10 类 API、Mock Worker、SSE、下载/ACK/TTL/清理和 M1 无落盘基线闭环 |
| M2 单卡 T2V | `DONE` | 8/8 | 真实单卡 T2V、进度/取消/清理以及最终 MP4 `memory`/`persistent` 两种部署后端均完成验证；M2-STORAGE-001 与 M2-ALL-003 PASS |
| M3 I2V 与内存输入 | `DONE` | 5/5 | 一次性内存图片通道、固定 I2V workflow、真实三方向/三时长/音频/取消和结束路径清理通过 |
| M4 四卡并发 | `DONE` | 5/5 | 物理GPU PID/UUID绑定、FIFO/配额、故障隔离、四级水位、1/2/4与20任务控制面及真实4×15秒/READY/慢读/中断重下矩阵全部通过 |
| M5 安全加固与发布 | `NOT_STARTED` | 0/7 | 生产加固、22 项验收、许可证 Gate、发布物和正式客户端 E2E 全部完成 |

## 5. P0 任务台账

### 5.1 前置任务

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| PRE-01 | P0 | 部署、硬件和运行时基线 | `DONE` | Codex（核查）/ User（GPU 确认） | — | §2.1–2.2、§17.3 | [环境基线与整改项](./H3_Private_Server_P0_PREFLIGHT.md#2-pre-01部署硬件和运行时基线) |
| PRE-02 | P0 | 许可证与部署资格初审 | `DONE` | Codex（初审）/ User（业务事实） | 业务部署信息 | §2.3、§21 | [有条件通过；最终 Gate 仍 OPEN](./H3_Private_Server_P0_PREFLIGHT.md#3-pre-02h3-许可证与部署资格初审) |
| PRE-03 | P0 | 架构与 P0 范围冻结 | `DONE` | Architecture | PRD 评审 | §22 | [已接受决策及待决 owner](./H3_Private_Server_P0_PREFLIGHT.md#4-pre-03p0-架构与范围冻结) |

### 5.2 M1：Gateway 与协议闭环

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| M1-01 | P0 | 工程目录、依赖锁定、配置和测试脚手架 | `DONE` | Codex | PRE-01、PRE-03 | §16 | `pyproject.toml`、`requirements.lock`、`app/`、`tests/`；`pip check` PASS |
| M1-02 | P0 | 配置、密钥、基础启动校验与日志脱敏基线 | `DONE` | Codex | M1-01 | §7、§11.1、§11.3、§17.3 | `config.py`、`errors.py`、`redaction.py`、`startup_checks.py`；无凭据/多进程 fail-closed 测试 PASS |
| M1-03 | P0 | Token 认证、任务归属、轮换与限流 | `DONE` | Codex | M1-02 | §7.3、§7.7、§9.1、§11.1 | 256-bit bearer、owner ownership、SIGHUP 原子轮换、rate/queue/owner/token/reader 限制；跨 owner 全路由 404 测试 PASS |
| M1-04 | P0 | 内存 Job Registry、状态机、幂等与 tombstone | `DONE` | Codex | M1-01、DEC-013、DEC-014、DEC-018 | §5.1B、§6、§13 | 原子语义化迁移、owner-scoped idempotency、30 秒 tombstone、ACK/DELETE/submit 竞态测试 PASS |
| M1-05 | P0 | octet-stream 内存上传、限额与 SHA 校验 | `DONE` | Codex | M1-03、M1-04 | §6.2、§7.4、§10.1、§11.2 | `request.stream()`→`bytearray`，强制 length/hash/type；失败清空和重试、无 tempfile canary PASS |
| M1-06 | P0 | health/capabilities/create/query/delete API | `DONE` | Codex | M1-03、M1-04 | §7.1–7.3、§7.7、§7.10 | 5 类基础 API 与脱敏响应 PASS；生产文档/OpenAPI 端点关闭 |
| M1-07 | P0 | submit、FIFO 队列和 Mock Worker | `DONE` | Codex | M1-04、M1-05、M1-06 | §7.5、§9 | 显式空 body submit、FIFO、16/8/4 配额、4 Mock Worker×并发1、失败注入 PASS |
| M1-08 | P0 | SSE、心跳与 1MB 环形事件缓冲 | `DONE` | Codex | M1-04、M1-07 | §3.2、§7.6、§10.1 | state/queue/progress/ready/error/purged + 非缓冲 heartbeat；1MB 上限、重放/resync/no-store 测试 PASS |
| M1-09 | P0 | RAM result、下载、ACK、TTL、清理与优雅退出 | `DONE` | Codex | M1-04、M1-06、DEC-007、DEC-008、DEC-015、DEC-016 | §6.4–6.5、§7.8–7.9、§10、§12.3 | chunk buffer+增量 SHA、从头下载、4 reader cap、ACK mismatch、hard TTL、竞态和 lifespan purge 测试 PASS |
| M1-10 | P0 | M1 单元、契约、失败和无落盘测试 | `DONE` | Codex | M1-02～M1-09 | §14、§18–19 | `M1-ALL-001`：94/94 PASS；独立只读审查未发现阻止 M1 DONE 的 must-fix |

### 5.3 M2：单卡 T2V

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| M2-01 | P0 | 固定运行时/模型版本并完成 A100 FP8 真实基准 | `DONE` | Platform/Runtime + ML/Product | PRE-01、M1-01 | §2.2、§8.3、§21 | 固定 revision/size/SHA 的 FP8 diffusion 经 hf-mirror 下载并通过完整 verifier；20-step 质量抽帧正常，记录真实耗时及 39,792MiB GPU/45,596MiB Worker RSS 峰值基线；INT8/r580 不阻塞 |
| M2-02 | P0 | 单卡 Headless Worker、loopback、预热和健康 | `DONE` | Platform/Runtime | M2-01 | §5.1D、§8.3、§9.1 | GPU0、127.0.0.1、tmpfs、节点预检、状态/恢复与生命周期通过；真实 H3 模型冷加载、预热和连续任务验证 PASS |
| M2-03 | P0 | T2V 固定 workflow 编译器与白名单 | `DONE` | Codex | M2-01、M2-02 | §8.2 | 摘要固定模板；仅允许 T2V 参数、受信模型枚举和必要节点；文件/网络/shell/表达式/任意 workflow 拒绝测试 PASS |
| M2-04 | P0 | `PrivateProgressBridge` | `DONE` | Codex | M1-08、M2-03 | §5.1E、§7.6 | sampling/VAE WS + encoding callback 映射为单调脱敏进度；一次性 token、固定 loopback 和 Registry 集成测试 PASS |
| M2-05 | P0 | `PrivateVideoStreamOutput` 与内存 MP4 编码 | `DONE` | Codex | M1-09、M2-03、DEC-011 | §5.1E、§11.2、§12 | RGB24/可选 s16le 双匿名 pipe→H.264/AAC-LC fMP4 stdout；metadata 清除、上限、失败、音频开关及真实 FFmpeg+ffprobe 合成测试 PASS |
| M2-06 | P0 | Worker interrupt/history/free 与异常清理 | `DONE` | Codex | M2-02～M2-05 | §6、§8.1、§9.2、§10.3 | 两阶段 READY、canonical UUID、Prompt 早释放、post-reset 清理 barrier、history/queue/free/interrupt、断连协调、降级恢复和 shutdown scrub 测试 PASS；锁定 Comfy 隐私补丁已纳入 verifier |
| M2-07 | P0 | T2V 功能矩阵和初步隐私验证 | `DONE` | ML/Product + Security | M1-10、M2-01～M2-06 | §18.1–18.2、§19.1–19.2 | 5/10/15 秒×横/竖/方形×音频开关真实 READY；size/hash、ffprobe、下载/ACK/410、取消、结果超限、`memory` profile 持久盘差分、RAM I/O 清理和脱敏日志检查 PASS |
| M2-08 | P0 | 最终 MP4 可选 RAM/受控落盘 | `DONE` | Codex | M1-09、M2-05～M2-07、DEC-021 | PRD v1.0 scope drift：§1.2–1.3、§3.1–3.2、§4、§5/§5.1B、§6.4、§10.1–10.3、§11.2、§18.2、§19.2、§21 | 部署级 `memory`（默认）/`persistent` store 已接入 Registry/Gateway；严格配置与模式匹配、客户端模式/路径拒绝、专用 0700 根、随机 0600 文件、`O_EXCL`/`O_NOFOLLOW`、`renameat2` 不覆盖发布、专用非阻塞 I/O、配额/min-free、下载/ACK、TTL/DELETE/失败/取消/shutdown/启动孤儿清理及故障重试通过 M2-STORAGE-001（106/106）和 M2-ALL-003（261/261）。仅 `memory` 计入 Zero-persistence；真实 H3 资格沿用 M2-E2E-002 |

### 5.4 M3：I2V 与内存输入

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| M3-01 | P0 | 一次性 asset token 和 `PrivateMemoryAssetLoad` | `DONE` | Codex | M1-05、M2-02 | §5.1E、§6.2 | 固定 `127.0.0.1:9189`、单次 capability；内部绑定 job/run/worker/`input_image`，冷加载 hard TTL≤300s，首次读取及所有终态立即撤销；真实 listener 和 Worker 节点注册 PASS |
| M3-02 | P0 | 图片验证、内存解码与原始字节早释放 | `DONE` | Codex | M3-01 | §6.2、§7.4 | 32MiB、单帧 PNG/JPEG/WebP、8192 边长/32MP 上限、EXIF 归一化和 RGB tensor；真实 torch runtime 三格式/非法格式测试与成功/失败 bytearray 擦除 PASS |
| M3-03 | P0 | I2V 固定 workflow | `DONE` | Codex | M2-03、M3-01 | §8.2 | `h3_i2v_v1.json` 固定官方来源/私有 SHA；只用 `PrivateMemoryAssetLoad`→`MiniMaxH3ImageToVideo.first_frame`，模型/节点/字段/拓扑白名单及 LoadImage/path/url/任意 graph 拒绝测试 PASS |
| M3-04 | P0 | I2V 取消、失败、Prompt/history 全路径清理 | `DONE` | Codex | M2-06、M3-02、M3-03 | §6、§9.2、§10.3 | RunLease 资产所有权转移、Prompt/剩余 asset 早擦除、token unregister、history/free/two-phase READY 和 shutdown 接线完成；组件故障与真实运行中取消、清场后继续服务 PASS |
| M3-05 | P0 | I2V 功能、异常和隐私测试 | `DONE` | Codex | M3-01～M3-04 | §18–19 | M3-COMP-001 84/84、M3-ALL-001 277/277；真实 A100 5/10/15 秒×横/竖/方×音频开关、下载/ACK→410、取消、持久盘差分与 RAM I/O 清空 PASS；无 `/upload/image`、文件输入、路径或预览 surface |

### 5.5 M4：四卡并发

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| M4-01 | P0 | 四 Worker 与 GPU0～3 固定绑定 | `DONE` | Codex | M2-07、M3-05 | §1.3、§5.1D、§8.3 | `deploy/m4/` 四进程编排与 Gateway executor pool；固定 GPU0～3、端口8188～8191、独立 tmpfs；M4-05修复CLI覆盖环境导致的物理聚卡，并增加NVIDIA PID→GPU UUID门禁，修复后真实四PID分别落在GPU0～3；M4-TOPOLOGY-001/M4-GPU-BIND-001 PASS |
| M4-02 | P0 | FIFO、每 Worker 并发 1、队列/用户/Token 限额 | `DONE` | Codex | M1-07、M4-01 | §9.1、§10.1 | 四 actor 共享严格 FIFO；单 Worker并发1、等待16、owner queued+running 8、Token running 4；不变量 fail-closed、队首不绕行、重复submit幂等和无跨 Worker 重放通过 M4-SCHED-001（7/7）及 M4-ALL-002（292/292） |
| M4-03 | P0 | Worker 状态、故障/OOM/WS 断开恢复 | `DONE` | Codex | M2-06、M4-01 | §9.2、§15.2、§18.4 | 独立 actor 隔离、当前任务稳定失败且不 replay、其余 Worker 继续调度；Supervisor 仅重启固定故障槽并清理其 tmpfs；OOM/编码失败→DEGRADED、连接/进程失败→OFFLINE，只有清场+节点+单 GPU 健康门禁后恢复；M4-FAIL-001（13/13）、M4-ALL-003（302/302）及目标 GPU0 runtime verifier PASS |
| M4-04 | P0 | NORMAL/PRESSURE/CRITICAL/EMERGENCY 水位 | `DONE` | Codex | M1-09、M4-02、DEC-017 | §10.2–10.3 | cgroup-aware有效内存最低384GiB；available≤160/96/64GiB进入三档压力，16GiB滞回+连续3×2秒恢复；PRESSURE限制>8MiB资产并收紧READY TTL至120s，CRITICAL拒绝新任务并清最早READY，EMERGENCY取消QUEUED并清全部非运行内容，采样失败fail closed且不以swap兜底；M4-MEM-001（18/18）、M4-ALL-004（320/320）及目标机只读采样PASS |
| M4-05 | P0 | 并发、连续任务、慢下载、READY 堆积和故障注入 | `DONE` | Codex | M4-01～M4-04 | §18.3–18.4、§19.1 | M4-LOAD-COMP-001覆盖1/2/4、连续20任务、READY、全部水位和失败注入；M4-LOAD-E2E-001真实4×15秒/4 READY/慢读/中断重下/ffprobe/ACK、持久盘差分和RAM清理PASS，530.492s、最低available354.61GiB、全程NORMAL；M4-ALL-005 323/323 |

### 5.6 M5：安全加固与发布

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| M5-01 | P0 | 日志脱敏全量审计与安全聚合指标 | `NOT_STARTED` | TBD | M1-10、M2-07、M3-05、M4-05、DEC-009 | §11.3、§15.1 | 审计 M1 基线并完成日志/指标泄露自动化测试 |
| M5-02 | P0 | 八类 fail-closed 启动检查 | `NOT_STARTED` | TBD | M2-01、M4-04 | §11.4、§15.2、§17.3 | 每类条件执行负向启动测试 |
| M5-03 | P0 | systemd/容器、权限、私网和防火墙加固 | `NOT_STARTED` | TBD | M5-02 | §11.1、§17 | 形成可复现生产部署配置 |
| M5-04 | P0 | `memory` 功能/隐私/安全 22 项验收 + `persistent` 生命周期矩阵 | `NOT_STARTED` | TBD | M1-10、M2-07、M2-08、M3-05、M4-05、M5-01～M5-03 | §18–19 | `memory` 逐项链接 22 项脱敏证据；`persistent` 单独验收受控写入范围和删除生命周期 |
| M5-05 | P0 | 正式客户端 E2E | `NOT_STARTED` | TBD | M5-04 | §20 M5 | 与正式客户端跑完整生命周期 |
| M5-06 | P0 | 运维手册、版本物料清单和故障/清理演练 | `NOT_STARTED` | TBD | M5-03、M5-04 | §8.3、§17、§20 | 固化发布物并记录演练结果 |
| M5-07 | P0 | 许可证与部署资格最终签署 | `NOT_STARTED` | TBD | PRE-02、M5-05 | §2.3、§21 | 对实际部署方案取得放行结论；关闭 P0-G01 |

## 6. P1 Backlog

P1 不计入 MVP 进度，只有在 P0 发布完成并通过独立设计评审后才能进入 `IN_PROGRESS`。

| ID | Priority | Deliverable | Status | Owner | Depends on | PRD | Evidence / Next action |
|---|---|---|---|---|---|---|---|
| P1-01 | P1 | HTTP Range 下载 | `NOT_STARTED` | TBD | P0-G01～P0-G18 CLOSED | §7.8 | 后续定义 206/416、TTL、ACK 和并发语义 |
| P1-02 | P1 | 参考视频输入与容量预算重评 | `NOT_STARTED` | TBD | P0-G01～P0-G18 CLOSED | §10.1 | 后续补全 API、格式、时长、workflow 和验收范围 |

## 7. 风险登记

概率在有实测或项目数据前保持 `TBD`，不填写主观数字。

| ID | 风险 | Probability | Impact | Status | 缓解措施 / 触发信号 | Owner | 下次复审 |
|---|---|---|---|---|---|---|---|
| R-01 | ComfyUI 或未批准路径导致用户内容落盘 | TBD | Critical | `OPEN` | M3 已验证一次性内存图片节点、固定 I2V workflow、真实任务持久文件清单不变，且无 `/upload/image`/LoadImage/Save/Preview；触发：任何输入/Prompt/帧落盘，或 `memory` 模式在持久化磁盘出现任何 MP4，或 `persistent` 模式在受控结果目录外出现媒体 | Security | M5 |
| R-02 | ASGI 或代理将大请求/响应溢写临时文件 | TBD | Critical | `OPEN` | 原始 octet-stream、自定义分块读取、P0 私网直连；触发：temp 目录写入 | TBD | M1 |
| R-03 | 四 Worker 与 READY buffer 导致主机 RAM 峰值过高 | TBD | High | `MITIGATED` | M4-04 已冻结effective RAM最低384GiB、160/96/64GiB水位及分级动作；M4-05真实4×15秒+4 READY最小available354.61GiB、聚合Worker RSS峰值143,560MiB且全程NORMAL，控制面20任务/27 READY通过。触发：生产进入PRESSURE、清理失败或OOM时重开 | Platform/Runtime | M5 |
| R-04 | A100 量化内核质量或性能不稳定 | TBD | High | `OPEN` | FP8 已真实出片且 20-step 抽帧无明显异常；A100 非原生 FP8 快路且 HDD 冷加载慢，M4 容量/时延阈值不达标时再重审 INT8/r580 或 NVMe | Platform/Runtime + ML/Product | M4 |
| R-05 | 编码器要求 seekable 文件，被迫创建临时 MP4 | TBD | Critical | `MITIGATED` | 固定 FFmpeg fragmented MP4 匿名 stdin/stdout pipe；合成及真实 5/10/15 秒 H3 视频/音频均经 ffprobe，通过持久盘清单差分 | Media/Worker | M5 |
| R-06 | 客户端不 ACK，结果长期占用 RAM 或受控磁盘配额 | TBD | High | `OPEN` | 600 秒 TTL 基线、不可无限延长的 hard cap 和压力清理，精确语义由 DEC-008 冻结；触发：READY 结果容量持续增长 | TBD | M1/M4 |
| R-07 | Gateway 崩溃导致任务和结果丢失 | TBD | Medium | `OPEN` | 明确非恢复语义、客户端可重试；触发：进程非计划退出 | TBD | M1/M5 |
| R-08 | 日志、traceback 或事件泄露 Prompt | TBD | Critical | `OPEN` | Gateway allowlist logger + 锁定 Comfy 隐私补丁；M2 真实正常/取消/超限日志未见 canary、token 或 traceback，M5 仍需自动化全源扫描 | Security | M5 |
| R-09 | root 管理员在运行期间抓取 RAM/VRAM | — | High | `ACCEPTED_RESIDUAL` | 明确排除在当前威胁模型外；若要求防御则需更换机密计算平台 | TBD | 发布评审 |
| R-10 | H3 许可证地域或 Hosted Service 限制阻止上线 | TBD | Critical | `OPEN` | PRE-02 已按中国大陆内部使用有条件通过；M5-07 最终复核。触发：地域、用户、公开/商业用途、分发或许可证变化 | Product/Compliance | M5 |
| R-11 | `persistent` profile 的最终 MP4 残留、目录越界/权限泄露或容量耗尽 | TBD | Critical | `OPEN` | 组件级专用根目录、0700/0600、dirfd、`O_NOFOLLOW`/`O_EXCL`、排他锁、随机名、不覆盖原子发布、总配额/min-free、全结束路径和启动 orphan 清理已通过；触发：受控目录外媒体、孤儿、权限/容量异常。目标加密卷与生产运维仍由 M5 复核 | Security + Platform | M5 |

## 8. 阻塞与发布门禁

### 8.1 当前工程阻塞

当前没有已确认工程 blocker。M2 的驱动与 FP8 模型问题均已关闭；M3 已完成，尚未开始的 M4～M5 工作和开放发布 Gate 不等同于工程阻塞。

后续新增 blocker 时必须记录：关联任务、发现日期、阻塞原因、owner、解除条件和下一动作；解除后保留历史记录。

| ID | Related task | Discovered | Blocker | Owner | Unblock condition | Next action | Status |
|---|---|---|---|---|---|---|---|
| BLK-M2-001 | M2-01、M2-02、M2-07 | 2026-08-13 | 当前 NVIDIA r560/CUDA 12.6 不满足原 production INT8 的 r580+/CUDA 13/cu130 固定组合 | Platform/Runtime | DEC-019 选择现有驱动 FP8 首次跑通路径，驱动升级不再是当前任务前置条件 | 保持 r560；仅在 FP8 不达阈值时重开 INT8/r580 优化评估 | `CLOSED — 2026-08-13` |
| BLK-M2-002 | M2-01、M2-02、M2-07 | 2026-08-13 | 当前选定 profile 所需的 FP8 diffusion 权重不存在，启动会 fail closed | ML/Product + Platform | FP8 文件 size/SHA 与 lock 一致，`compatibility_fp8` verifier 和真实 model warmup PASS | 已通过 hf-mirror 下载固定 revision、验证 size/SHA 并完成真实矩阵 | `CLOSED — 2026-08-13` |

### 8.2 发布门禁

OPEN Gate 不等同于当前任务 `BLOCKED`，但在发布前必须全部关闭。下表是管理视角的 5 个聚合门禁，第 8.3 节是可计算的 18 个详细 P0 Gate。

| ID | Gate | Status | 对应详细 Gate | Owner | 关闭条件 | Evidence |
|---|---|---|---|---|---|---|
| RG-01 | 许可证与部署资格 | `OPEN` | P0-G01 | Product/Compliance | PRE-02 已有条件通过；M5-07 按实际部署和最新许可证最终放行 | [初审记录](./H3_Private_Server_P0_PREFLIGHT.md#3-pre-02h3-许可证与部署资格初审) |
| RG-02 | A100 模型质量、性能和容量基准 | `CLOSED` | P0-G02、P0-G03、P0-G11、P0-G12 | Platform/Runtime + ML/Product | 单卡质量/性能、四卡物理绑定、调度/隔离、水位和持续负载容量均有实测证据 | M2-E2E-002、M2-FAIL-002、M4-GPU-BIND-001、M4-SCHED-001、M4-FAIL-001、M4-MEM-001、M4-LOAD-E2E-001 |
| RG-03 | PRD 22 项验收 | `OPEN` | P0-G04～P0-G17 | TBD | 功能 8、隐私 8、安全 6 全部 PASS | — |
| RG-04 | 正式客户端 E2E | `OPEN` | P0-G18 | TBD | 创建至 ACK/过期/取消全流程 PASS | — |
| RG-05 | 生产安全与启动检查 | `OPEN` | P0-G15～P0-G17 | TBD | 网络、权限、swap、dump、目录和 fail-closed 验证通过 | — |

### 8.3 P0 Gate 追踪

| Gate | 状态 | 关联任务 | Evidence / Next action |
|---|---|---|---|
| P0-G01 法务许可与部署资格 | `OPEN` | PRE-02、M5-07 | PRE-02 已按中国大陆内部使用有条件通过；发布前完成最新许可证复核和 M5-07 |
| P0-G02 硬件与运行时基线 | `CLOSED` | PRE-01、M2-01 | 4×A100/RAM、r560/CUDA 12.6 + FP8 BOM、源码/补丁/workflow/四模型 SHA 和完整 verifier PASS；INT8/r580 非当前基线 |
| P0-G03 A100 模型可行性 | `CLOSED` | M2-01、M2-07 | 单 A100 真实 5/10/15 秒三方向、音频开关与 20-step 质量 sanity 通过；峰值 GPU/RSS 与冷加载耗时已记录，四卡容量留 M4 |
| P0-G04 Gateway 协议闭环 | `CLOSED` | M1-03～M1-10 | 10 类 API、SSE、Mock T2V/I2V 生命周期契约测试 PASS（M1-ALL-001） |
| P0-G05 认证和对象级授权 | `CLOSED` | M1-03、M5-04 | 未认证、全对象路由跨 owner 404、轮换与限流测试 PASS；M5 做生产复核 |
| P0-G06 状态机原子与幂等 | `CLOSED` | M1-04、M1-10 | create/submit/ACK/DELETE 幂等及 submit×DELETE、ACK×DELETE、上传 lease 竞态 PASS |
| P0-G07 内存资产无落盘 | `CLOSED` | M1-05、M3-01～M3-05 | 原始流上传→RunLease 所有权转移→一次性 loopback→Worker 内存解码闭环；真实 I2V 前后 Comfy 持久文件和 Worker RAM I/O 清单一致，失败/取消擦除测试 PASS |
| P0-G08 Workflow 安全边界 | `PARTIAL` | M2-03、M3-03、M5-04 | T2V/I2V 固定模板、官方/私有摘要、节点/字段/模型/拓扑白名单及危险输入拒绝 PASS；待 M5 发布复核 |
| P0-G09 三个隐私节点 | `CLOSED` | M2-04、M2-05、M3-01 | `PrivateProgressBridge`、`PrivateVideoStreamOutput`、`PrivateMemoryAssetLoad` 全部实现并经真实 H3 T2V/I2V 时序、节点注册与清理验证 |
| P0-G10 编码与完整性 | `CLOSED` | M1-09、M2-05、M2-07、M2-08 | M2-E2E-002 已完成真实 H3 编码资格；M2-STORAGE-001 完成 `memory`/`persistent` 两后端字节完整性、size/SHA、`no-store`、从头下载和 ACK 组件闭环 |
| P0-G11 四卡调度与隔离 | `CLOSED` | M4-01～M4-05 | 四个Worker PID经NVIDIA UUID核验分别绑定GPU0～3；严格FIFO/16-8-4配额、单槽Supervisor/OOM/WS/编码隔离、1/2/4并发、20任务及真实4×15秒持续负载全部PASS，无任务重放或跨槽影响 |
| P0-G12 容量与内存压力 | `CLOSED` | M4-04～M4-05 | 384GiB最低有效内存、160/96/64GiB水位及动作经M4-MEM-001覆盖；真实4×15秒+4 READY最低available354.61GiB、聚合GPU106,762MiB/Worker RSS143,560MiB、全程NORMAL，慢读/中断重下和控制面20任务PASS |
| P0-G13 ACK、TTL 与全路径清理 | `CLOSED` | M1-09、M2-06、M2-08、M3-04 | Gateway、真实 T2V/I2V、两种结果后端的 ACK/TTL/DELETE/失败/取消/shutdown/启动 orphan、asset token/原始图片、清理失败保留与 sweep 重试均 PASS |
| P0-G14 Zero-persistence | `PARTIAL` | M1-10、M2-07、M2-08、M3-05、M5-04 | `memory` profile 的真实 T2V/I2V 持久目录差分、Worker RAM I/O 和 history 清理通过；`persistent` 只验受控范围/删除生命周期。swap 仍开启，M5 全盘/dump/重启验收待做 |
| P0-G15 网络与 OS 加固 | `OPEN` | M5-02～M5-03 | 已发现 swap 开启和网络边界未验证；完成端口、权限、swap、dump 和沙箱整改 |
| P0-G16 启动检查 fail-closed | `PARTIAL` | M2-08、M5-02 | M2 verifier 已覆盖运行时边界；M2-08 的结果根路径、权限/owner、symlink、unmanaged entry、排他锁、配额/min-free 负向测试 PASS；M5 八类生产检查仍未完成 |
| P0-G17 安全可观测性 | `PARTIAL` | M2-08、M5-01、M5-04 | M2-08 已验证服务器路径/文件名不出 API、错误被归一化为稳定 `RESULT_STORAGE_FAILED`；M5 仍需完成日志、指标、错误、SSE、health 全量脱敏测试 |
| P0-G18 全量验收与客户端 E2E | `OPEN` | M5-04～M5-06 | 完成 22 项验收、负载/故障和 E2E |

## 9. 决策日志

状态使用 `PENDING`、`ACCEPTED`、`AMENDED`、`REJECTED`、`SUPERSEDED`。日志只追加；被修订或替代的决策不得删除。

| ID | 主题 | Status | 当前决定或待决问题 | 依据 / 影响 | Date |
|---|---|---|---|---|---|
| DEC-001 | 隐私模型 | `AMENDED` | 输入、Prompt、workflow、latent、帧、音频中间数据与预览只驻 RAM/VRAM并 best-effort 清除；最终 MP4 介质由 DEC-021 修订；仍不承诺防 root 实时抓内存 | PRD §1、§6、§10；2026-08-13 经 DEC-021 修订 | 2026-08-12 |
| DEC-002 | Gateway 持久化 | `ACCEPTED` | MVP 单 Gateway、无持久化任务/队列，重启不恢复 | PRD §5、§9 | 2026-08-12 |
| DEC-003 | 外部执行边界 | `ACCEPTED` | 对外 REST+SSE；仅固定白名单 workflow；禁止任意节点图 | PRD §1、§7、§8 | 2026-08-12 |
| DEC-004 | GPU 拓扑 | `ACCEPTED` | 4×A100 单卡单 Worker，Worker 并发 1，不做单任务多卡 | PRD §1、§9 | 2026-08-12 |
| DEC-005 | 结果销毁 | `ACCEPTED` | READY 结果在 ACK 或 TTL 后 PURGED | PRD §1、§6、§7、§13 | 2026-08-12 |
| DEC-006 | Gateway 技术栈 | `AMENDED` | Python FastAPI/Starlette、单 Gateway 进程、单 ASGI worker且 P0 不引入 Rust继续有效；“所有用户态数据保存在 RAM”中的最终 MP4 部分由 DEC-021 修订 | [PRE-03](./H3_Private_Server_P0_PREFLIGHT.md#41-已接受决策)；2026-08-13 经 DEC-021 修订 | 2026-08-12 |
| DEC-007 | 结果传输模式 | `AMENDED` | Worker 仍增量推送 chunk；结果后端增量计算摘要并在编码、封存均成功后才 READY；生成时直推客户端不进 P0；仅 RAM 缓冲部分由 DEC-021 修订 | [PRE-03](./H3_Private_Server_P0_PREFLIGHT.md#41-已接受决策)；2026-08-13 经 DEC-021 修订 | 2026-08-12 |
| DEC-008 | READY TTL 语义 | `ACCEPTED` | `ready_at+600s` 为不可延长 hard deadline；访问不延期，PRESSURE及以上将现有与新READY单向收紧至最长120秒，压力解除不恢复旧deadline；到期停止reader并清理 | 生产水位与120秒压力TTL已由DEC-017冻结 | 2026-08-12 |
| DEC-009 | 聚合指标持久化 | `PENDING` | 批准前不持久化 aggregate metrics | Security/Observability；M5-01 前关闭 | — |
| DEC-010 | 首尾帧模式 | `ACCEPTED` | 不进入 P0，也不自动进入 P1；P0 仅 T2V 和单图 I2V | [PRE-03](./H3_Private_Server_P0_PREFLIGHT.md#41-已接受决策) | 2026-08-12 |
| DEC-011 | 编码实现 | `ACCEPTED` | P0 使用 CPU FFmpeg 受控 pipe；PyAV/硬件编码不自动 fallback；编码成功前不得 READY | M2-05 固定构建和参数并实测 | 2026-08-12 |
| DEC-012 | AI 生成标识 | `PENDING` | 内部结果默认不额外写标识；任何公开输出先满足许可证披露和业务政策 | Product/Compliance；RC 前关闭 | — |
| DEC-013 | 销毁后查询 | `ACCEPTED` | PURGED 后保留 30 秒 owner-scoped 无内容 tombstone；owner GET=410，重复 ACK=PURGED，重复 DELETE=204，未知/无权=404 | [PRE-03](./H3_Private_Server_P0_PREFLIGHT.md#41-已接受决策) | 2026-08-12 |
| DEC-014 | 失败状态可见期 | `ACCEPTED` | FAILED/CANCELLED 净化状态保留 30 秒，但 Prompt、资产、部分结果和 history 立即清理；之后 PURGED | [PRE-03](./H3_Private_Server_P0_PREFLIGHT.md#41-已接受决策) | 2026-08-12 |
| DEC-015 | 下载中生命周期 | `ACCEPTED` | 外部保持 READY；内部 reader refcount；允许受限多路从头读取；ACK/DELETE/hard TTL 关闭新旧 reader 并清理 | M1-09 覆盖慢读和全部竞态 | 2026-08-12 |
| DEC-016 | 错误 ACK | `AMENDED` | 格式错误为 422；ACK 仅含 `size_bytes`，合法但大小不匹配为 409 `ACK_MISMATCH`，不销毁结果，可在 TTL 内重试；SHA-256 只用于下载校验 | 2026-08-14 经 DEC-022 修订 | 2026-08-12 |
| DEC-017 | 运行阈值 | `ACCEPTED` | 4×A100 profile要求cgroup-aware effective RAM≥384GiB；available `>160GiB=NORMAL`、`≤160GiB=PRESSURE`、`≤96GiB=CRITICAL`、`≤64GiB=EMERGENCY`。恢复需超过当前边界16GiB且连续3个2秒采样，每次降一级；PRESSURE拒绝>8MiB资产并将READY TTL收紧至120s，CRITICAL拒绝create/submit并按最早READY清理，EMERGENCY取消QUEUED并清全部非运行内容；不因水位取消RUNNING/ENCODING，不计swap，采样失败按EMERGENCY | M2/M3峰值、M4-MEM-001及目标机503.56GiB effective基线；M4-LOAD-E2E-001真实4×15秒+4 READY最低available354.61GiB且全程NORMAL，持续负载余量复核完成 | 2026-08-13 |
| DEC-018 | 上传完成后的状态 | `ACCEPTED` | 上传校验成功后 slot verified 并回 CREATED；可恢复错误清 buffer 后回 CREATED；仅显式 `/submit` 可转 QUEUED | M1-04/M1-07 按此实现 | 2026-08-12 |
| DEC-019 | M2 量化与驱动路径 | `ACCEPTED` | 保持现有 r560/CUDA 12.6，以显式 `compatibility_fp8` / `fp8_scaled` profile 先完成真实跑通；INT8/r580 仅在 FP8 不达标或后续优化获批时重审 | 用户明确选择；解除 BLK-M2-001，不改变 M2 退出质量/性能/隐私门槛 | 2026-08-13 |
| DEC-020 | M2 预热语义 | `ACCEPTED` | 固定 workflow 的真实模型/媒体预热作为部署资格验证执行；Gateway 启动只做模型摘要、节点、单 GPU 和健康检查，不在启动期生成合成媒体 | 避免启动时产生无业务结果；首单冷加载及任务后隐私清理耗时已纳入 M2 基准 | 2026-08-13 |
| DEC-021 | 最终 MP4 存储模式 | `ACCEPTED` | Worker 增量推送最终编码 MP4；结果后端封存成功后才 READY，生成时不直推客户端。部署级 `memory`（默认）/`persistent`；persistent 仅允许 Gateway 最终结果后端在专用受控目录写编码 MP4，客户端不可选模式或路径；输入、Prompt、workflow、latent、帧和音频中间数据保持 RAM/VRAM；ACK/TTL/DELETE/失败/取消/shutdown/下次启动清理，不恢复任务、不提供历史/图库；仅 `memory` 具 Zero-persistence 声明 | 用户明确选择；修订 DEC-001/DEC-006/DEC-007 的纯 RAM 结果介质部分，其余威胁模型、技术栈及非直推语义继续有效；不改变 DEC-005 销毁语义 | 2026-08-13 |
| DEC-022 | v1 客户端接口契约 | `ACCEPTED` | 客户端统一使用 HTTPS；capabilities 改为 `audio_supported`、`ready_ttl_seconds`、`server_version` 与嵌套 `limits`；公开分辨率仅 `768×768`；create 继续使用 `width`/`height`；T2V/I2V assets、服务端 asset_id、ACK `size_bytes`/`job_id,state` 与 DELETE 204 语义冻结 | 用户明确指定；服务端、客户端脚本、接口文档和契约测试同步 | 2026-08-14 |

## 10. 测试与验证

### 10.1 测试矩阵

| Test suite | Scope | Status | Last run | Evidence / Next action |
|---|---|---|---|---|
| Unit | M1 状态机/安全 + M2/M3 pipeline + M4 topology/scheduler/failure/memory/load | `PASS` | 2026-08-14 | 259 unit cases；新增同一Scheduler生命周期的1/2/4并发与连续20任务、慢读/中断重下，以及CLI槽位和NVIDIA PID→GPU UUID绑定测试 |
| Contract | 10 类 API、SSE、schema、错误码、headers 与 M4 admission/pressure | `PASS` | 2026-08-14 | 59 cases；PRESSURE health与大资产拒绝、CRITICAL create拒绝使用稳定脱敏响应；既有FIFO/16-8-4契约继续通过 |
| Integration | Gateway↔4×Comfy pipeline + global scheduler/admission/recovery | `PASS`（M1～M4 scope） | 2026-08-14 | 四个真实Comfy endpoint按物理GPU UUID精确路由；生产Scheduler/Pool/Supervisor及真实4×15秒callback/result/download/ACK链路通过 |
| Functional | T2V/I2V、方向、时长、音频、取消、下载、四 Worker | `PASS`（M2～M4 scope） | 2026-08-14 | 单卡完整T2V/I2V矩阵及真实4×15秒T2V同时准入、4 READY、H.264/24fps、size/SHA、下载/ACK→410通过；最终PRD验收仍归M5 |
| Privacy | 磁盘、日志、history、swap、dump、重启、410、no-store | `PASS`（M2～M4 `memory` scope + M2-08 component scope） | 2026-08-14 | 真实四卡15秒矩阵持久文件差分、四Worker RAM I/O清理和ACK→410通过；I2V/persistent既有证据继续通过；swap/dump/重启/M5待最终验收 |
| Security | 认证、越权、workflow、路径、端口、脱敏、GPU绑定 | `PASS`（M1～M4 component scope） | 2026-08-14 | T2V/I2V白名单与token边界继续通过；四Worker readiness新增NVIDIA PID→GPU UUID真实性门禁，错误物理聚卡fail closed |
| Load | 1/2/4 并发、20 任务、READY、慢下载、水位 | `PASS`（M4 scope） | 2026-08-14 | 控制面同一四槽生命周期覆盖1/2/4与连续20任务、27 READY；真实4×15秒、4 READY、慢读/中断重下、530.492s、最低available354.61GiB且全程NORMAL |
| Failure injection | Worker、FFmpeg、WS、OOM、断网、ACK、TTL、SIGTERM、asset/result I/O | `PASS`（M1～M4 scope） | 2026-08-14 | M4-FAIL-001的Supervisor/OOM/编码/WS/actor隔离与无replay继续通过；M4-05叠加持续负载、reader中断和绑定错误fail-closed，未在目标GPU故意制造真实OOM |
| Client E2E | 正式客户端完整生命周期 | `NOT_RUN` | — | M5-05 运行 |

### 10.2 PRD 验收追踪

PRD v1.0 的 22 项数量和最终状态口径不因 M2-08 改变：功能、Zero-persistence 和安全验收统一在默认 `memory` profile 完成。`persistent` profile 明确不具 Zero-persistence 资格，另按 M2-08 的“仅最终 MP4 受控写入 + 全生命周期删除”矩阵验收，不能用于通过 ZP-02。

#### 功能验收：0/8

| ID | 验收项 | Status | Evidence |
|---|---|---|---|
| FA-01 | 4 个 Worker 分别绑定 4 张 A100 | `PARTIAL` | M4-GPU-BIND-001已用NVIDIA compute PID→GPU UUID证明4个PID分别落在GPU0～3，且真实4×15秒任务通过；M5正式验收前不计最终PASS |
| FA-02 | T2V 和 I2V 可输出 768p MP4 | `PARTIAL` | 真实 T2V/I2V 三方向/三时长已通过；M5 正式验收前仍不计最终 PASS |
| FA-03 | 可返回队列和生成进度 | `PARTIAL` | M1/M4-02 契约已验证动态队列位置、严格FIFO及16上限，M2真实状态/进度链通过；M5正式客户端复验后计PASS |
| FA-04 | 可取消 QUEUED/RUNNING/ENCODING 任务 | `PARTIAL` | M1 状态覆盖 + M2 真实运行中取消通过；M5 统一验收后计 PASS |
| FA-05 | READY 结果可被客户端流式下载 | `PARTIAL` | M2 真实 T2V 下载、长度/摘要和响应头通过；M5 客户端复验后计 PASS |
| FA-06 | ACK 后 PURGED，结果接口返回 410 | `PARTIAL` | M2 真实 ACK→410 通过；M5 统一验收后计 PASS |
| FA-07 | TTL 到期后自动 PURGED | `NOT_RUN` | — |
| FA-08 | Worker 故障不影响其他 Worker 的任务 | `PARTIAL` | M4-FAIL-001验证单槽退出/OOM/WS/编码/actor异常不重放、其他Worker继续且仅故障槽重启；M4-05持续负载和物理绑卡fail-closed通过，M5正式验收后计PASS |

#### Zero-persistence 验收：0/8

| ID | 验收项 | Status | Evidence |
|---|---|---|---|
| ZP-01 | 持久化磁盘不出现输入媒体 | `PARTIAL` | M3 `memory` profile 真实 I2V 前后 Comfy 持久文件清单不变；测试 client 参考图位于 `/dev/shm` 且已删除，M5 全盘扫描待做 |
| ZP-02 | 持久化磁盘不出现最终或临时 MP4 | `PARTIAL` | `memory` profile 的真实 T2V/I2V 持久盘差分通过；`persistent` profile 按设计产生受控 final/part MP4，不适用于本项；M5 全盘待验 |
| ZP-03 | 不出现帧目录、缩略图或预览文件 | `PARTIAL` | M2 真实 Worker RAM I/O 与持久文件清单通过；M5 待验 |
| ZP-04 | Prompt 不进入应用日志、访问日志和 ComfyUI history | `PARTIAL` | M2 锁定补丁、真实正常/取消/超限日志与 history 清理通过；M5 自动化全源扫描待验 |
| ZP-05 | swap 已关闭且测试期间使用量为 0 | `NOT_RUN` | — |
| ZP-06 | CPU/GPU core dump 未生成 | `NOT_RUN` | — |
| ZP-07 | 服务端重启后无法恢复旧任务内容 | `NOT_RUN` | — |
| ZP-08 | 所有媒体响应包含 `Cache-Control: no-store` | `PARTIAL` | M1 契约 + M2/M3 真实结果响应通过；M5 统一复验后计 PASS |

#### 安全验收：0/6

| ID | 验收项 | Status | Evidence |
|---|---|---|---|
| SA-01 | ComfyUI 端口无法从外部网络访问 | `NOT_RUN` | — |
| SA-02 | 未认证请求无法创建、查询或下载任务 | `NOT_RUN` | — |
| SA-03 | 用户不能提交任意 workflow | `NOT_RUN` | — |
| SA-04 | 用户不能指定服务器文件路径或模型路径 | `NOT_RUN` | — |
| SA-05 | job_id 不构成越权访问凭据 | `NOT_RUN` | — |
| SA-06 | 日志脱敏自动化测试通过 | `NOT_RUN` | — |

### 10.3 测试运行记录

每次运行追加一行，不覆盖历史结果。

| Run ID | Date | Scope | Environment | Result | Evidence / Notes |
|---|---|---|---|---|---|
| BASELINE-001 | 2026-08-12 | Repository artifact inventory | Workspace | `PASS` | 建立基线时仅有 PRD；此结果不代表任何产品功能通过 |
| PREFLIGHT-HW-001 | 2026-08-12 | GPU/CPU/RAM/OS/storage/runtime/security inventory | Target host | `PASS` | 盘点完成；确认 4×A100 40GB 和约 503.56GiB RAM；PF-01～PF-06 仍需按里程碑关闭。见 [PRE-01](./H3_Private_Server_P0_PREFLIGHT.md#2-pre-01部署硬件和运行时基线) |
| PREFLIGHT-ENC-001 | 2026-08-12 | H.264/AAC fragmented MP4 stdout pipe smoke test | Target host FFmpeg 4.2.7 | `PASS` | 合成短样本输出 2542 bytes；不代表 H3 负载和并发已通过 |
| PREFLIGHT-LIC-001 | 2026-08-12 | Official H3 LICENSE and Q&A integrity/review | HF commit `939557d` | `PASS` | 中国大陆私人研究/内部使用初审 `CONDITIONAL_PASS`；P0-G01 仍 OPEN。见 [PRE-02](./H3_Private_Server_P0_PREFLIGHT.md#3-pre-02h3-许可证与部署资格初审) |
| PREFLIGHT-DEC-001 | 2026-08-12 | P0 scope, stack and M1 lifecycle decisions | PRD/priority plan | `PASS` | 关闭 DEC-006/007/008/010/011/013/014/015/016/018；保留 DEC-009/012/017 |
| M1-UNIT-001 | 2026-08-12 | Registry、memory store、scheduler、auth/config/redaction/startup | Python 3.13.11 / pytest 9.1.1 | `PASS` | 37/37；含 hard TTL、reader cap、FIFO/16-8-4 配额、轮换、shutdown 清理及并发竞态 |
| M1-CONTRACT-001 | 2026-08-12 | 10 类 HTTP API、SSE、T2V/I2V Mock lifecycle | FastAPI 0.141.1 / httpx ASGI | `PASS` | 53/53；含 create→submit→READY→download→ACK→410、I2V raw upload、全路由对象授权 |
| M1-PRIV-001 | 2026-08-12 | M1 workspace file diff、audit/error canaries、no-store | Isolated pytest tmp path | `PASS` | 2/2；未发现测试 canary 落盘或进入审计/错误响应；不代表目标主机全盘扫描通过 |
| M1-FAIL-001 | 2026-08-12 | 上传失败重试和错误边界 | FastAPI/httpx ASGI | `PASS` | 2/2；另有 unit Worker stage/result limit/ACK/TTL/SIGTERM 注入随 M1-UNIT-001 通过 |
| M1-ALL-001 | 2026-08-12 | Full M1 regression + warnings-as-errors + dependency integrity | Python 3.13.11 | `PASS` | `PYTHONDEVMODE=1 python -W error -m pytest`：94/94；`pip check`：No broken requirements；compileall PASS |
| M2-CUDA-001 | 2026-08-13 | 单 GPU runtime tensor smoke | A100-SXM4-40GB / torch 2.10.0+cu126 / GPU0 only | `PASS` | 仅一张 A100 可见且 CUDA tensor/matmul 成功；DEC-019 已将此 runtime 选为 FP8 首次跑通基线，但尚不是 H3 模型资格证据 |
| M2-MODEL-001 | 2026-08-13 | 模型物料 size/SHA 核验 | 固定 HF revision / local runtime | `BLOCKED` | text encoder、video VAE、audio VAE 三个共享文件 SHA-256 与 lock 一致；当前所需 FP8 diffusion 缺失，`compatibility_fp8` profile fail closed；INT8 diffusion 已延期为非阻塞项 |
| M2-WORKER-001 | 2026-08-13 | Headless Comfy、GPU0、loopback 与私有节点注册 smoke | ComfyUI v0.32.0 / 127.0.0.1:8188 | `PASS`（foundation） | 单 GPU/loopback 启动、system_stats/object_info 与私有节点注册通过；之后新增的零持久化补丁已做 source/hash/test 验证，但真实 H3 预热未运行 |
| M2-MEDIA-001 | 2026-08-13 | 匿名 RGB24/s16le→H.264/AAC-LC fMP4 | system FFmpeg 4.2.7 / ffprobe | `PASS` | 视频/音频均超过 pipe buffer，连续 3 次完整编码与 ffprobe 通过；另覆盖音频关闭、短输入、sink/进程失败、512MiB 上限 |
| M2-SOURCE-001 | 2026-08-13 | 锁定 Comfy source/privacy patch/workflow/private runtime inventory | `runtime.lock.json` + verifier | `PASS` | patch reverse-check、源码/补丁/私有 runtime SHA、精确 dirty set、launcher shell syntax 和 clean tmpfs staging boundary 通过 |
| M2-ALL-001 | 2026-08-13 | Full repository regression after M2 component implementation | Python 3.13.11 / pytest 9.1.1 | `PASS` | 226/226；覆盖 compiler/client/callback/executor/nodes/FFmpeg/lifecycle/verifier 和 M1 回归；不包含真实 H3 模型生成 |
| M2-E2E-001 | 2026-08-13 | 真实 768p T2V、5/10/15 秒、方向、音频与隐私矩阵 | Target A100 host | `BLOCKED` | BLK-M2-002；未产出真实 H3 MP4，PRD 验收仍 0/22 |
| M2-MODEL-002 | 2026-08-13 | FP8 diffusion 下载、固定 revision/size/SHA 与完整 runtime verifier | hf-mirror transport / locked HF revision | `PASS` | 20,958,205,608-byte FP8 diffusion 与 lock SHA 一致；分片已清理；`M2_RUNTIME_OK profile=compatibility_fp8` |
| M2-E2E-002 | 2026-08-13 | 真实单卡 T2V 5/10/15 秒、横/竖/方形、音频开关、编码/下载/ACK 与初步隐私 | A100 GPU0 / r560 / torch cu126 / FP8 | `PASS` | 三个真实 MP4 均经 size/SHA、H.264 24fps、可选 AAC 32k stereo、metadata、`no-store`、ACK→410 检查；20-step 抽帧 sanity 正常。5 秒 1-step smoke 52.01s、结果约 2.03MiB，采样峰值 GPU 39,792MiB、Worker RSS 45,596MiB；HDD 冷初始化约 215～218s |
| M2-FAIL-001 | 2026-08-13 | 真实取消后清理并继续执行 | A100 GPU0 / locked Comfy source | `FAIL` | 取消清理暴露动态卸载列表索引竞态；未泄露用户内容，未错误发布 READY；作为修复前证据保留 |
| M2-FAIL-002 | 2026-08-13 | 修复后真实取消→下一任务→结果超限与清理 | A100 GPU0 / patched runtime | `PASS` | 稳定模型对象引用补丁通过；`cancel=PASS`、`RESULT_TOO_LARGE=PASS`、持久文件差分与 RAM I/O 清理 PASS，日志仅稳定错误码 |
| M2-ALL-002 | 2026-08-13 | M2 修复后完整仓库回归、依赖、编译和 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | 228/228；`pip check`、compileall、`bash -n` PASS；隐私补丁 reverse-check 和完整 FP8 verifier PASS |
| M2-STORAGE-001 | 2026-08-13 | M2-08 最终 MP4 `memory`/`persistent` store、API/schema、callback/lifespan 与生命周期故障注入 | Python 3.13.11 / 隔离 0700 结果根 / Mock 最终 MP4 字节 | `PASS` | 106/106；含 API 14、schema 42、callback 18、main lifecycle 15、persistent store 17。覆盖部署级模式与注入 store 一致性、客户端路径/模式拒绝、原子不覆盖发布、慢 I/O/取消收敛、size/SHA/下载/ACK、TTL/DELETE/失败/取消/shutdown/startup orphan、权限/owner/symlink/排他锁、quota/min-free、pread/unlink/fsync 失败及稳定 507；未重复运行 GPU 生成 |
| M2-ALL-003 | 2026-08-13 | M2-08 完成后的严格模式完整仓库回归、依赖、编译和 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：261/261；`pip check`：No broken requirements；compileall 与 `bash -n deploy/m2/start_worker.sh` PASS |
| M3-COMP-001 | 2026-08-13 | 资产 broker/Registry ownership、I2V compiler、三个私有节点、executor/lifecycle/runtime lock | Python 3.13.11 / pytest 9.1.1 | `PASS` | 84/84；一次性/过期/重放/role scope、成功/失败擦除、固定 I2V graph、恶意节点/路径拒绝、取消/清理和 app 接线通过；实际 listener 仅绑定 127.0.0.1 |
| M3-NODE-001 | 2026-08-13 | `PrivateMemoryAssetLoad` 真实 Worker runtime 图片解码 | torch 2.10.0+cu126 / Pillow / CPU memory | `PASS` | PNG/JPEG/WebP 均直接解码为 `[1,H,W,3]` float tensor；非法字节返回稳定 `PRIVATE_ASSET_DECODE_FAILED`；未创建输入文件 |
| M3-E2E-001 | 2026-08-13 | 真实单卡 I2V 首条主路径 | A100 GPU0 / r560 / FP8 / `memory` profile | `PASS` | 1344×768、5秒、4-step：113.304s、4,002,295 bytes；H.264 24fps、size/SHA、`no-store`、下载、ACK→410、持久目录差分和 RAM I/O 清理 PASS |
| M3-E2E-002 | 2026-08-13 | 真实 I2V 5/10/15秒、横/竖/方、音频开关、取消与隐私矩阵 | A100 GPU0 / r560 / FP8 / `memory` profile | `PASS` | 3 个 1-step MP4 均经 size/SHA、H.264 24fps、可选 AAC、下载/ACK→410；结果 1.95/5.03/4.64MB，峰值 GPU 37,242MiB、Worker RSS 49,640MiB；运行中取消、持久目录差分和 RAM I/O 清理 PASS；HDD 每条冷装载约219～223s |
| M3-ALL-001 | 2026-08-13 | M3 完成后的严格模式完整仓库回归、依赖、编译和 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：277/277（unit 217、contract 56、privacy 2、failure 2）；`pip check`、compileall、`bash -n` PASS |
| M4-TOPOLOGY-001 | 2026-08-13 | 初版四 Comfy Worker 进程/端口/tmpfs 与 Gateway 逻辑拓扑 | 4×A100 host / r560 / FP8 / loopback | `PASS`（逻辑拓扑；物理绑卡证据已由M4-GPU-BIND-001取代） | 四PID、端口8188～8191、节点能力及Gateway health/capabilities通过；M4-05发现CLI覆盖环境可使物理聚卡，因此本记录不再作为GPU0～3物理独立性的证据 |
| M4-WARMUP-001 | 2026-08-13 | 四逻辑Worker同时准入与H3 T2V预热 | 4 Worker / `compatibility_fp8` / `memory` profile | `PASS`（媒体链；物理四卡证据已由M4-LOAD-E2E-001取代） | 四个768×768、5秒、1-step任务由4个逻辑worker处理；H.264/24fps、size/SHA、下载/ACK、持久文件差分及RAM I/O清理通过。该记录未核验NVIDIA PID→GPU UUID，不作为物理四卡负载证据 |
| M4-ALL-001 | 2026-08-13 | M4-01 完成后的严格模式全仓回归、依赖、编译与 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：285/285（unit 225、contract 56、privacy 2、failure 2）；`pip check`、compileall、`bash -n deploy/m2/start_worker.sh deploy/m4/start_workers.sh` PASS |
| M4-SCHED-001 | 2026-08-13 | 四 Worker 全局 FIFO、单槽并发与16/8/4 admission | Python 3.13.11 / deterministic 4-actor scheduler + HTTP ASGI | `PASS` | 7/7（unit 5、contract 2）；覆盖4 running+16 waiting、第17个QUEUE_FULL、owner queued+running 8、第9个RATE_LIMITED、Token running 4、严格队首不绕行、重复submit不重复占配额、并发submit不超配和单任务只分配一次 |
| M4-ALL-002 | 2026-08-13 | M4-02 完成后的严格模式全仓回归、依赖、编译与 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：292/292（unit 230、contract 58、privacy 2、failure 2）；`pip check`、compileall、`bash -n deploy/m2/start_worker.sh deploy/m4/start_workers.sh` PASS；M4-02未重复运行GPU媒体矩阵 |
| M4-FAIL-001 | 2026-08-13 | 单 Worker 退出、GPU OOM、WebSocket/编码/actor 异常隔离与健康恢复 | Python 3.13.11 / production Scheduler+Pool+Supervisor / fake Worker process | `PASS` | 13/13；实际运行 `start_workers.sh` Supervisor 子进程并使 slot0 退出，只有固定 slot0 重启且 slot1～3 保持原进程；确定性 Registry/Comfy 故障注入验证当前任务稳定失败且不 replay、其他 actor 继续、DEGRADED/OFFLINE 不接单，只有精确 tmpfs 清场、私有节点和单 GPU health 全部通过才恢复 |
| M4-RUNTIME-001 | 2026-08-13 | 脱敏 GPU OOM 类别与锁定 Comfy runtime 完整性 | Target A100 GPU0 / `compatibility_fp8` | `PASS` | Comfy 补丁只输出 `H3_PRIVATE_GPU_OOM` 或通用失败，不输出原始异常/traceback；patch reverse-check、更新后源码/补丁/四模型 SHA 及单卡 CUDA 边界通过，输出 `M2_RUNTIME_OK profile=compatibility_fp8`；未故意在目标 GPU 制造真实 OOM |
| M4-ALL-003 | 2026-08-13 | M4-03 完成后的严格模式全仓回归、依赖、编译与 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：302/302（unit 239、contract 58、privacy 2、failure 3）；`pip check`、compileall、`bash -n deploy/m2/start_worker.sh deploy/m4/start_workers.sh`、Comfy patch reverse-check PASS |
| M4-MEM-001 | 2026-08-13 | 四级主机内存水位、滞回、准入、TTL与清理动作 | Python 3.13.11 / real Registry+Scheduler+ASGI / injected cgroup samples | `PASS` | 18/18；覆盖NORMAL/PRESSURE/CRITICAL/EMERGENCY、160/96/64GiB精确包含边界、16GiB+连续3采样恢复、>8MiB资产拒绝、READY TTL 600→120s只缩不延、最早READY清理、QUEUED取消/全部非运行清理、RUNNING保护、cgroup限额、最低384GiB及采样失败EMERGENCY fail-closed |
| M4-MEM-HOST-001 | 2026-08-13 | DEC-017 目标机有效内存只读采样 | Target 4×A100 host / cgroup-aware procfs | `PASS` | `deploy/m4/memory_profile.py`：effective total503.56GiB、available约490GiB、NORMAL；最低384GiB与160/96/64GiB阈值满足，swap capacity明确未计入。初始基线已由M4-LOAD-E2E-001的真实持续负载复核完成 |
| M4-ALL-004 | 2026-08-13 | M4-04 完成后的严格模式全仓回归、依赖、编译与 launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：320/320（unit256、contract59、privacy2、failure3）；`pip check`、compileall及`bash -n deploy/m2/start_worker.sh deploy/m4/start_workers.sh` PASS |
| M4-LOAD-COMP-001 | 2026-08-14 | 1/2/4并发、连续20任务、READY、慢读/中断、全部水位与失败注入组合 | Python 3.13.11 / production Scheduler+Registry+pressure+Supervisor tests | `PASS` | 51/51专项通过；同一四槽Scheduler依次完成1/2/4并发及5×4连续任务，无重复分配并累计27 READY；多chunk慢读不延hard TTL，中断后状态仍READY且可从byte 0重下；既有四级水位、Worker/OOM/WS/编码和shell Supervisor注入继续PASS |
| M4-GPU-BIND-001 | 2026-08-14 | 四Worker物理GPU绑定真实性与fail-closed门禁 | 4×A100 / NVIDIA PID→GPU UUID / ports8188～8191 | `PASS` | 验收发现ComfyUI `--cuda-device 0`覆盖父进程CUDA环境并导致物理聚卡；改为传实际slot，并在readiness强制compute PID→physical GPU UUID。修复后四个PID分别映射GPU0～3；错误聚卡单测拒绝，真实四卡任务通过 |
| M4-LOAD-E2E-001 | 2026-08-14 | 四个15秒真实H3、4 READY、慢读、中断重下与容量清理 | 4×A100 / r560 / FP8 / `memory` profile | `PASS` | 4个768×768、15秒、1-step任务分别在4个物理GPU执行，530.492s完成；结果1,740,642/2,754,878/1,335,865/3,172,195 bytes，H.264/24fps、size/SHA、慢读、中断后从头重下、ACK→410、持久盘差分及四Worker RAM I/O清空PASS。最低available354.61GiB，聚合GPU峰值106,762MiB、Worker RSS峰值143,560MiB，全程NORMAL |
| M4-ALL-005 | 2026-08-14 | M4-05完成后的严格模式全仓回归、依赖、编译和launcher syntax | Python 3.13.11 / pytest 9.1.1 | `PASS` | `PYTHONDONTWRITEBYTECODE=1 PYTHONDEVMODE=1 python -W error -m pytest`：323/323（unit259、contract59、privacy2、failure3）；`pip check`、compileall及`bash -n deploy/m2/start_worker.sh deploy/m4/start_workers.sh` PASS；验收后服务/端口为空且四Worker tmpfs清场PASS |
| API-V1-002 | 2026-08-14 | 客户端 v1 契约收敛：HTTPS、capabilities、768×768、assets、size-only ACK 与 DELETE 204 | Python 3.13.11 / FastAPI / httpx ASGI | `PASS` | 契约专项 56/56；全仓 320/320；服务端 Schema/路由、命令行客户端、README、PRD、优先级计划和接口文档同步。未重跑真实 GPU，既有模型与四卡资格证据不变 |

## 11. 开发日志

按日期追加关键进展；不要把每个微小改动都写成里程碑。

| Date | Area | Completed | Next | Related IDs |
|---|---|---|---|---|
| 2026-08-12 | Baseline | 建立 PRD v1.0 Draft 对应的优先级计划和开发进度基线；产品代码、测试、workflow 与部署均未开始 | 指派 PRE-01～PRE-03，随后启动 M1-01 | PRE-01～PRE-03、M1-01 |
| 2026-08-12 | P0 Preflight | 完成目标主机基线、许可证初审与架构/范围冻结；记录 6 项环境整改；产品实现仍为 0/34 | 启动 M1-01；按里程碑关闭 PF-01～PF-06 和 DEC-009/012/017 | PRE-01～PRE-03、M1-01 |
| 2026-08-12 | M1 Gateway | 完成单进程 FastAPI Gateway、认证/轮换/限流、内存状态机与资产/结果/SSE 生命周期、10 类 API、4 Mock Worker 和优雅清理；94/94 自动化验证通过 | 启动 M2-01，固定真实模型/ComfyUI/PyTorch/CUDA/量化运行时并做单卡 A/B | M1-01～M1-10、P0-G04～P0-G07、P0-G10、P0-G13～P0-G14 |
| 2026-08-13 | M2 single-card T2V | 完成固定 T2V compiler、两个私有节点、匿名 FFmpeg encoder、loopback callback、Comfy client/executor、两阶段 READY、清理/恢复/lifecycle、零持久化 Comfy 补丁、runtime lock/verifier/launcher；226/226 PASS | 补齐 FP8 diffusion；保持 r560/CUDA 12.6 跑真实 FP8 预热、基准与完整 M2-07；仅在 FP8 不达标时重审 INT8/r580 | M2-01～M2-07、BLK-M2-001/002、P0-G02/G03/G08～G10/G13/G14/G16、DEC-019 |
| 2026-08-13 | M2 real qualification | 通过 hf-mirror 获取并校验固定 FP8 diffusion；完成真实 5/10/15 秒三方向、音频开关、20-step 质量 sanity、取消/结果超限、size/hash/ffprobe/ACK/410 和初步无落盘矩阵；修复取消后动态卸载竞态；228/228 回归 PASS | 启动 M3-01；将 HDD 模型卷迁移 NVMe 作为性能改进，M4 冻结四卡容量/水位 | M2-01、M2-02、M2-07、BLK-M2-002、P0-G02/G03/G10、M2-E2E-002、M2-FAIL-002 |
| 2026-08-13 | M2-08 scope/start | 用户批准最终 MP4 增加部署级 `memory`（默认）/`persistent` 结果后端；明确客户端不可选择路径/模式，输入、Prompt 与所有中间数据仍只驻 RAM/VRAM；完成初版 store/config/API 接入并进入安全加固与全量回归 | 关闭存储清理/竞态/慢盘审查项，通过后标记 M2-08 DONE；随后启动 M3 | M2-08、DEC-021、R-11、P0-G10/G13/G14/G16/G17 |
| 2026-08-13 | M2-08 completion | 完成部署级 `memory`/`persistent` 最终结果后端、配置与 API 契约；persistent 使用受控专用目录、随机 0600 文件、原子不覆盖发布和专用非阻塞 I/O，并在 ACK/TTL/DELETE/失败/取消/shutdown/startup 清理。清理/存储失败 fail closed 且保留句柄重试；106/106 专项和 261/261 全量 PASS | 启动 M3-01；M5 在目标加密卷复核 persistent 运维与残留风险 | M2-08、DEC-021、R-11、P0-G10/G13/G14/G16/G17、M2-STORAGE-001、M2-ALL-003 |
| 2026-08-13 | M3 I2V + memory input | 完成 RunLease 图片所有权转移、job/run/worker/role scoped 一次性 loopback asset broker、PNG/JPEG/WebP 内存节点、固定摘要 I2V compiler、executor/lifecycle/capabilities 和演示/无落盘验收入口；84/84 专项、277/277 全量及真实 5/10/15 秒三方向/音频/取消矩阵 PASS | 启动 M4-01；把模型迁移 NVMe 以改善约 8 分钟 HDD 冷首条时延，并在四卡负载后冻结 DEC-017 | M3-01～M3-05、P0-G07/G08/G09/G13/G14、M3-COMP-001/M3-NODE-001/M3-E2E-001/002/M3-ALL-001 |
| 2026-08-13 | M4-01 four-worker topology | 完成四进程 launcher、GPU0～3/端口8188～8191/独立 tmpfs 固定绑定门禁、Gateway 四 executor 精确路由和逐 Worker 健康状态；真实四卡 health 4/4、并行预热、内存下载/ACK 与清理验证 PASS，285/285 全量回归通过 | 启动 M4-02，验证全局 FIFO、每 Worker 并发1与16/8/4配额；随后做故障隔离、水位和完整负载矩阵 | M4-01、P0-G11、FA-01、M4-TOPOLOGY-001、M4-WARMUP-001、M4-ALL-001 |
| 2026-08-13 | M4-02 global scheduling | 完成四 Worker 共享严格 FIFO、单 Worker并发1、等待队列16、owner提交8、Token运行4以及内容安全调度不变量；组件和HTTP并发验证7/7、全量292/292 PASS | 启动 M4-03，验证Worker退出/OOM/WS/编码失败隔离与DEGRADED健康恢复 | M4-02、P0-G11、FA-03、M4-SCHED-001、M4-ALL-002 |
| 2026-08-13 | M4-03 fault isolation | 完成独立 Worker actor 隔离、无自动 replay、OOM/编码失败 DEGRADED、进程/WS失败 OFFLINE、显式健康恢复和固定槽 Supervisor 重启/清场；13/13 专项、302/302 全量及目标 GPU0 runtime verifier PASS | 启动 M4-04，实测四级内存水位、滞回和动作；M4-05 再执行目标四卡长时组合故障/负载矩阵 | M4-03、P0-G11、FA-08、M4-FAIL-001、M4-RUNTIME-001、M4-ALL-003 |
| 2026-08-13 | M4-04 memory pressure | 完成cgroup-aware有效内存采样、384GiB最低门禁、160/96/64GiB四级水位、16GiB/3×2秒恢复及分级资产/任务准入、TTL、READY和非运行清理；18/18专项、320/320全量及目标机503.56/约490GiB NORMAL采样PASS | 启动M4-05，执行连续20任务、四个15秒、慢下载、READY堆积和真实四卡组合故障，复核持续负载安全余量 | M4-04、DEC-017、R-03、P0-G12、M4-MEM-001/M4-MEM-HOST-001/M4-ALL-004 |
| 2026-08-14 | M4-05 sustained load | 修复Comfy CLI覆盖环境导致的物理聚卡，加入NVIDIA PID→GPU UUID门禁；完成1/2/4与连续20任务控制面、全部水位/故障组合及真实4×15秒、4 READY、慢读/中断重下/ACK/清理矩阵。最低available354.61GiB且全程NORMAL；323/323全量回归PASS | 启动M5-01/M5-02，完成全源脱敏审计、八类生产启动检查、swap/core dump整改；随后执行22项正式验收和客户端E2E | M4-05、P0-G11/G12、R-03、M4-LOAD-COMP-001/M4-GPU-BIND-001/M4-LOAD-E2E-001/M4-ALL-005 |
| 2026-08-14 | Client API v1 alignment | 按客户端标准收敛 HTTPS、capabilities 新字段与 limits、公开 768×768、服务端 I2V asset_id、size-only ACK/精简响应和 DELETE 204；客户端脚本及接口文档同步，320/320 PASS | M5-05 使用正式 HTTPS 客户端执行真实 E2E；部署前配置受信证书和私网边界 | DEC-022、API-V1-002、M5-05 |

## 12. 文档与范围变更日志

该日志只追加。任务拆分、优先级、分母、Gate 或 PRD 基线变化必须记录。

| Change ID | Date | Change | Reason | Impact | Approved by |
|---|---|---|---|---|---|
| CHG-001 | 2026-08-12 | 建立优先级计划和进度文档 | 将 PRD 转换为可执行与可追踪基线 | 未改变 PRD 产品范围；产品实现仍为 0% | TBD |
| CHG-002 | 2026-08-12 | 完成 P0 前置工作并写入证据、决策和整改项 | 为 M1 提供可执行环境事实与协议语义 | PRE 进度变为 3/3；产品实现仍为 0/34；首尾帧明确不在 P0；新增待实现错误码 `ACK_MISMATCH` | User（业务事实）/ Architecture |
| CHG-003 | 2026-08-12 | 完成并记录 M1 Gateway 与 Mock Worker 协议闭环 | 用户要求实施 M1 并在简单测试后更新进度 | M1 变为 10/10 DONE；产品实现 10/34；P0-G04～G06 CLOSED，G07/G10/G13/G14 记为 M1 部分证据；未改变 M2～M5 或最终验收范围 | User（实施授权）/ Codex（实现与验证） |
| CHG-004 | 2026-08-13 | 实施并记录 M2 单卡 T2V 组件及运行时门禁 | 用户要求实施 M2、简单测试并更新进度 | M2-03～M2-06 DONE，产品实现 14/34；M2-01/02/07 因真实 runtime/model 阻塞，里程碑仍 IN_PROGRESS；未改变范围、分母或 22 项验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-005 | 2026-08-13 | M2 当前执行路径改为保持 r560/CUDA 12.6、FP8 先跑通 | 用户明确选择不升级现有驱动 | 关闭 BLK-M2-001；当前 blocker 从 2 个降为 1 个。M2-01 改以 FP8 真实基准作为当前完成证据，INT8/r580 变为条件性优化；M2 仍为 4/7，产品进度、P0/P1、任务分母和 22 项验收均不变 | User |
| CHG-006 | 2026-08-13 | 通过 hf-mirror 补齐 FP8 模型并完成 M2 单卡真实资格验证 | 用户要求从 hf-mirror 下载并完成 M2 | 关闭 BLK-M2-002；M2 从 4/7 变为 7/7 DONE，产品实现从 14/34 变为 17/34；P0-G02/G03/G10 CLOSED。未改变 P0/P1 范围、任务分母或最终 22 项验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-007 | 2026-08-13 | 新增并启动 P0 `M2-08`：最终 MP4 可选 RAM/受控落盘 | 用户明确要求输入图片、Prompt 和中间帧保持纯内存，仅最终 MP4 可选择落盘 | M2 从 7 项增至 8 项，产品分母从 34 增至 35；实施期间 M2 为 7/8、产品为 17/35；新增 DEC-021/R-11。`memory` 保持原 PRD Zero-persistence，`persistent` 为明确的非 ZP profile；18 Gate 与 22 项数量不变，但验收 profile 分流；P0-G10 暂回 PARTIAL | User |
| CHG-008 | 2026-08-13 | 完成并记录 P0 `M2-08` 及 M2 里程碑 | 用户要求实施 M2-08 并写入进度文档 | M2 从 7/8 变为 8/8 DONE，产品实现从 17/35 变为 18/35（51.4%）；P0-G10 恢复 CLOSED，详细 Gate 从 5/18 变为 6/18；G13/G14/G16/G17 保持后续范围未关闭，PRD 验收仍 0/22；真实 H3 资格沿用 M2-E2E-002 | User（实施授权）/ Codex（实现与验证） |
| CHG-009 | 2026-08-13 | 完成并记录 P0 M3 单图 I2V 与纯内存输入链 | 用户要求开始实施 M3 | M3 从 0/5 变为 5/5 DONE，产品实现从 18/35 变为 23/35（65.7%）；P0-G07/G09/G13 关闭，详细 Gate 从 6/18 变为 9/18；I2V 进入 capabilities，仍不包含首尾帧或参考视频；PRD 最终验收保持 0/22 | User（实施授权）/ Codex（实现与验证） |
| CHG-010 | 2026-08-13 | 完成并记录 P0 M4-01 四 Worker 固定绑定 | 用户要求实施 M4-01 并写入进度文档 | M4 从 0/5 变为 1/5 IN_PROGRESS，产品实现从 23/35 变为 24/35（68.6%）；P0-G11 从 OPEN 变为 PARTIAL，详细 CLOSED Gate 仍为 9/18；未改变任务分母、P0/P1 或 PRD 22 项验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-011 | 2026-08-13 | 完成并记录 P0 M4-02 全局调度与配额 | 用户要求实施 M4-02 并写入进度文档 | M4 从1/5变为2/5 IN_PROGRESS，产品实现从24/35变为25/35（71.4%）；P0-G11保持PARTIAL且详细CLOSED Gate仍为9/18；未改变任务分母、P0/P1或PRD 22项验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-012 | 2026-08-13 | 完成并记录 P0 M4-03 Worker 故障隔离与恢复 | 用户要求实施 M4-03 并写入进度文档 | M4 从2/5变为3/5 IN_PROGRESS，产品实现从25/35变为26/35（74.3%）；P0-G11保持PARTIAL且详细CLOSED Gate仍为9/18，FA-08由NOT_RUN变为PARTIAL；目标四卡长时组合故障仍属M4-05，未改变分母、P0/P1或PRD 22项验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-013 | 2026-08-13 | 完成并记录P0 M4-04四级内存水位并关闭DEC-017 | 用户要求实施M4-04并写入进度文档 | M4从3/5变为4/5 IN_PROGRESS，产品实现从26/35变为27/35（77.1%）；P0-G12从OPEN变为PARTIAL，详细CLOSED Gate仍9/18；待决事项3→2。M4-05仍负责持续负载复核，未改变分母、P0/P1或PRD 22项验收口径 | User（实施授权）/ Codex（阈值实施与验证） |
| CHG-014 | 2026-08-14 | 完成并记录P0 M4-05及M4四卡里程碑 | 用户要求完成M4-05验收并写入进度文档 | M4从4/5变为5/5 DONE，产品实现从27/35变为28/35（80.0%）；P0-G11/G12关闭，详细CLOSED Gate从9/18变为11/18，RG-02关闭，R-03改为MITIGATED。验收中修复物理聚卡门禁；不改变任务分母、P0/P1或PRD 22项最终验收口径 | User（实施授权）/ Codex（实现与验证） |
| CHG-015 | 2026-08-14 | 收敛客户端 v1 接口标准并同步服务端 | 用户明确指定 HTTPS、capabilities 字段、单一 768×768、assets/asset_id、size-only ACK、DELETE 与服务端错误码契约 | 不改变任务分母、P0/P1、Gate 数或 22 项验收；公开 API 不再接受横/竖分辨率，DEC-016 经 DEC-022 修订；服务端/客户端/文档同步并通过 API-V1-002 | User（契约确认）/ Codex（实现与验证） |

## 13. 更新规则

1. 优先级以优先级计划为唯一来源；PRD 定义需求，本文件只记录事实。
2. 每次任务开始/结束、代码评审、测试运行、决策、风险/阻塞变化或发布时，在当日更新本文件和“最后更新”日期。
3. 每位负责人同一时间最多维护一个主任务为 `IN_PROGRESS`；该任务必须有下一动作。
4. `DONE` 必须同时具备实现、验证、隐私/安全影响检查及可追踪的脱敏证据；“代码写完”不足以标记 `DONE`。
5. `BLOCKED` 必须填写原因、owner、解除条件、下一动作和发现日期；解除后保留历史。
6. 决策、测试运行、开发日志和变更日志只追加；部分修订的决策标为 `AMENDED`，完全替代的决策标为 `SUPERSEDED`，均不得删除。
7. 范围或任务拆分变化必须通过 `CHG-*` 记录，并同步更新仪表盘分母；里程碑仍以退出条件判定。
8. 日期统一使用 ISO-8601；未知值写 `TBD`，未运行写 `NOT_RUN`，不得填写猜测值。
9. 本文档及其证据不得记录 Prompt、Token、完整 job_id、原始文件名、用户媒体、媒体/hash、完整 workflow、服务器用户名、敏感路径或未经清洗的 traceback。
10. 证据优先链接到 commit、PR、自动化测试报告或仓库内配置；外部证据必须保证权限和脱敏。
