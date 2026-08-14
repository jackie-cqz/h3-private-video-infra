# H3 私有视频生成服务端——优先级实施计划

> 文档版本：v1.5  
> 文档状态：Draft  
> 建立日期：2026-08-12  
> 最后更新：2026-08-14  
> 需求基线：[H3_Private_Server_PRD.md](./H3_Private_Server_PRD.md) v1.0 Draft + `PLAN-CHG-002`（最终 MP4 可选受控落盘）  
> 进度记录：[H3_Private_Server_PROGRESS.md](./H3_Private_Server_PROGRESS.md)  
> 适用范围：H3 Private Server MVP 与紧随其后的增强项

---

## 1. 文档目的

本文档把 PRD 转换为可执行、可验收、可追踪的开发计划，并明确 P0、P1 的边界、依赖顺序和发布门禁。

- 本文档回答“先做什么、做到什么程度才算完成”。
- 进度文档回答“当前做到哪里、有什么证据、有什么阻塞”。
- PRD 仍是产品需求来源；最终 MP4 存储介质这一处由用户批准的 `PLAN-CHG-002` / `DEC-021` 补充并部分取代 PRD v1.0，后续应同步形成 PRD v1.1。
- 任务 ID 一经使用不得复用。范围变化必须同时更新优先级计划和进度文档。

## 2. 优先级定义

| 优先级 | 定义 | 发布规则 |
|---|---|---|
| P0 | MVP 上线不可缺少的功能、隐私、安全、部署和合规工作 | 任一 P0 任务或 P0 Gate 未完成，MVP 不得发布 |
| P1 | 不阻塞 MVP 首发，但能改善传输能力或扩展输入形式的近期增强 | P0 稳定发布后实施；不得扩大 M2-08 已批准的持久化范围或削弱安全保证 |

优先级判定规则：

1. PRD 明确标为 P0 的项目直接归入 P0。
2. PRD 的核心目标、成功指标、`SV-PRIV-001`～`SV-PRIV-012`、启动失败条件及第 19 节验收标准均视为 P0。
3. PRD 明确标为 P1 的 HTTP Range 下载和参考视频能力归入 P1。
4. 开放问题不自动进入开发范围；先形成决策记录，再决定是否新增或调整任务。
5. 修复会导致用户内容落盘、越权访问或外部暴露 Worker 的缺陷，始终按 P0 处理。

## 3. 范围总览

### 3.1 P0：MVP 发布范围

P0 必须交付：

- 4×A100 单卡单 Worker、最多四路并发的 H3 推理服务；
- T2V 和 I2V，支持三种 768p 方向、5/10/15 秒、24fps、音频开关；
- REST + SSE API 全闭环：认证、创建、上传、提交、查询、事件、下载、ACK、取消和销毁；
- 固定白名单 ComfyUI workflow，禁止任意节点图和文件型输入输出；
- 输入、Prompt、workflow 参数、latent、帧、音频中间数据和预览只驻留 RAM/VRAM；
- 最终 MP4 默认驻留 RAM，也可由部署方启用受控磁盘结果缓存；仅 RAM 模式具备 PRD Zero-persistence 声明；
- H.264/AAC-LC MP4 通过匿名 pipe 编码，并完成大小和 SHA-256 完整性校验；
- FIFO 调度、容量上限、内存水位、TTL、异常与优雅退出清理；
- 私网边界、认证授权、日志脱敏、swap/core dump/目录权限等安全加固；
- 功能、契约、隐私、安全、负载、故障注入及正式客户端端到端验收；
- H3 许可证、地域、主体和部署用途检查通过。

### 3.2 P1：首发后增强范围

- HTTP `Range` 结果下载；
- 参考视频输入，以及随之进行的 API、workflow、资产上限和主机内存预算重评。

### 3.3 不在当前计划内

以下内容维持 PRD 的非目标定义，不以 P1 名义隐式纳入：

- 防御 root/宿主机管理员在运行期间主动抓取 RAM/VRAM；
- GPU 机密计算、可信执行环境；
- 用户任务、素材、历史或授权元数据的持久化与断点恢复；M2-08 的受控最终 MP4 缓存是唯一例外，且不提供图库、永久保留或重启恢复；
- 任意 ComfyUI workflow、服务端图库、2K/超分后处理；
- 模型训练、微调和量化工具链；
- 单任务跨四卡切分、多机高可用集群、匿名公网服务。

### 3.4 P0 默认容量基线

以下值按 PRD 作为首个可执行基线；M2/M4 实测后可以收紧，放宽则必须经过容量与隐私评审。

| 项目 | P0 基线 |
|---|---:|
| Prompt UTF-8 长度 | 32KB |
| 单张输入图片 | 32MB |
| 单任务输入资产总量 | 64MB |
| 单任务结果缓冲 | 512MB |
| READY 结果 TTL | 600 秒 |
| 事件环形缓冲 | 1MB/任务 |
| 全局队列长度 | 16 |
| 同时运行任务 | 4 |

## 4. P0 前置工作

前置工作不计入 M1～M5 的产品实现进度，但必须在对应依赖点前完成。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| PRE-01 | 部署与硬件基线确认 | 记录目标服务器的 4×A100 40GB、主机 RAM、NVMe、OS、网络、驱动和模型可用性；给出可复现的环境清单 | 无 | §2.1–2.2、§17.3 |
| PRE-02 | 许可证与部署资格初审 | 明确服务器所在地、使用主体所在地、内部/Hosted Service 场景、地域限制、通知义务和是否需书面授权；形成可审计结论 | 业务部署信息 | §2.3、§21 |
| PRE-03 | P0 架构与范围冻结 | 关闭 DEC-006 和 DEC-010，冻结 P0 范围与工程技术栈；为其余待决项指定 owner 和最迟关闭点 | PRD 评审 | §22 |

## 5. P0 实施计划

### 5.1 M1：Gateway 与协议闭环

目标：不接真实模型，先通过 Mock Worker 完成安全、纯内存的协议闭环。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| M1-01 | 工程与测试脚手架 | 建立 PRD 推荐的 `app/`、`custom_nodes/`、`workflows/`、`deploy/`、`tests/` 结构；锁定依赖；提供本地测试入口 | PRE-01、PRE-03 | §16 |
| M1-02 | 配置、密钥、基础启动校验与日志脱敏基线 | 配置从安全来源注入；认证缺失时拒绝启动；建立统一日志/异常清洗基线和可扩展启动检查框架；敏感配置、请求体和 traceback 不进入日志 | M1-01 | §7、§11.1、§11.3、§17.3 |
| M1-03 | 认证、授权与限流 | 实现至少 256-bit API Token、轮换接口/流程、单 Token 和单用户限制、任务所有权校验；job_id 不能作为访问凭据 | M1-02 | §7.3、§7.7、§9.1、§11.1 |
| M1-04 | 内存 Job Registry 与状态机 | 实现原子、幂等状态迁移；Idempotency-Key 冲突检测；短期无内容 tombstone；进程重启不恢复任务 | M1-01、DEC-013、DEC-014、DEC-018 | §5.1B、§6、§13 |
| M1-05 | 内存资产上传 | 仅接收 `application/octet-stream`；强制 Content-Length；分块限额和 SHA-256 校验；仅允许声明的 asset_id；失败重试先清旧 buffer；验证不产生临时文件 | M1-03、M1-04 | §6.2、§7.4、§10.1、§11.2 |
| M1-06 | 基础 API | 实现 health、capabilities、创建、查询、DELETE；响应不泄露路径、用户名、拓扑、驱动或用户内容 | M1-03、M1-04 | §7.1–7.3、§7.7、§7.10 |
| M1-07 | 提交、队列与 Mock Worker | 仅 `/submit` 后进入 FIFO；验证资产完整性；实现队列上限和 Mock Worker 分配 | M1-04、M1-05、M1-06 | §7.5、§9 |
| M1-08 | SSE 事件 | 实现 state、queue、progress、ready、error、purged、heartbeat；事件延迟正常路径不超过 2 秒；每任务缓冲不超过 1MB | M1-04、M1-07 | §3.2、§7.6、§10.1 |
| M1-09 | 内存结果、下载、ACK、TTL 与优雅退出 | 结果仅驻 RAM；增量计算 size/SHA-256；支持从头下载、`no-store`、ACK/TTL/DELETE 竞态清理；ACK 后 5 秒内 PURGED；SIGTERM 时拒绝新任务并取消、清理全部内存任务 | M1-04、M1-06、DEC-007、DEC-008、DEC-015、DEC-016 | §6.4–6.5、§7.8–7.9、§10、§12.3 |
| M1-10 | M1 验证 | 单元和 API 契约测试覆盖状态机、认证、上传、队列、SSE、下载、ACK、TTL、错误码、并发竞态及磁盘差分基线 | M1-02～M1-09 | §14、§18–19 |

M1 退出条件：认证、创建、上传、提交、查询、SSE、取消、下载、ACK 和 TTL 均通过 Mock Worker 契约测试，且测试期间无用户内容落盘。

### 5.2 M2：单卡 T2V 集成

目标：在一张 A100 上完成真实 H3 T2V、进度、取消，以及最终 MP4 的默认内存/可选受控磁盘结果后端。

当前运行时选型（DEC-019）：M2 首次跑通固定使用现有 NVIDIA r560 驱动、CUDA 12.6、PyTorch cu126 和显式 `compatibility_fp8` / `fp8_scaled` profile。先完成真实单卡出片及质量、耗时、RAM/VRAM 基准；只要 FP8 达到 DEC-017 冻结的阈值，M2 不要求升级驱动，也不要求先完成 INT8 A/B。r580+/CUDA 13/cu130 与 INT8 ConvRot 降为条件性优化候选，仅在 FP8 不达标或后续性能优化获批时重新评估；禁止静默 fallback。

模型获取规则：允许使用 `https://hf-mirror.com` 作为 Hugging Face 下载传输入口，但 `runtime.lock.json` 中固定的仓库、revision、文件名、字节数和 SHA-256 才是信任根；镜像重定向、断点续传或缓存均不得改变校验标准，也不得使用未固定的 `latest`。模型只进入受控只读模型目录，下载分片在摘要通过后清除。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| M2-01 | 模型和运行时基线 | 固定 ComfyUI commit/tag、Python、PyTorch/CUDA、comfy-kitchen、量化内核、模型 SHA-256、workflow 和自定义节点版本；以现有 r560/CUDA 12.6 的显式 FP8 profile 完成 A100 真实出片及质量、耗时、峰值 RAM/VRAM 基准。INT8/r580 仅在 FP8 不达标或优化获批时评估，不阻塞首次跑通 | PRE-01、M1-01 | §2.2、§8.3、§21 |
| M2-02 | 单卡 Headless Worker | Worker 仅监听 loopback；固定 GPU；完成预热、健康检查和 IDLE/BUSY/DEGRADED/OFFLINE 状态管理 | M2-01 | §5.1D、§8.3、§9.1 |
| M2-03 | T2V 固定 workflow 编译器 | 仅允许替换 Prompt、尺寸、帧数/时长、seed、steps、audio 和内部 token；拒绝任意 class_type、路径、网络、Shell、表达式和文件 I/O 节点 | M2-01、M2-02 | §8.2 |
| M2-04 | `PrivateProgressBridge` | 将采样、VAE 解码和编码进度映射为脱敏内部事件；不得传递 Prompt、文件名或完整 workflow | M1-08、M2-03 | §5.1E、§7.6 |
| M2-05 | `PrivateVideoStreamOutput` 与编码 | 通过受控 pipe/BytesIO 输出 H.264/AAC-LC MP4；24fps、32kHz 双声道；音频可关闭；删除敏感 metadata；Worker/FFmpeg 不得创建帧目录、临时 MP4 或预览。M2-08 的 Gateway `persistent` 结果后端所用受控 `.part`→`.mp4` 是唯一例外 | M1-09、M2-03、DEC-011 | §5.1E、§11.2、§12 |
| M2-06 | Worker 控制与全路径清理 | 集成 prompt、WebSocket、interrupt、history、free；成功、失败、取消、断连和编码失败均清除 history、Prompt、引用及部分结果 | M2-02～M2-05 | §6、§8.1、§9.2、§10.3 |
| M2-07 | T2V 验证 | 覆盖 768×768、5/10/15 秒和音频开/关；验证 size/hash、进度、取消、编码失败及 `memory` profile 的初步 Zero-persistence | M1-10、M2-01～M2-06 | §18.1–18.2、§19.1–19.2、DEC-022 |
| M2-08 | 最终 MP4 可选 RAM/受控落盘 | 新增仅由部署配置选择的 `memory`（默认）/`persistent` 最终结果存储；客户端不得选择模式或服务器路径。Worker/FFmpeg 仍仅通过匿名 pipe 输出，输入、Prompt、workflow、latent、帧、音频中间数据和预览不得落盘。`persistent` 使用部署方预建的专用目录、随机 0600 文件和原子发布，并受根目录/owner/权限/符号链接/排他锁、单结果上限、总配额及最低剩余空间检查。capabilities/READY 只公开模式；两模式保持 size/SHA、`no-store`、无 Range、下载和 ACK 语义。ACK、TTL、DELETE、失败、取消、Gateway shutdown 和下次启动均清理受管部分/完整文件；存储或清理失败必须 fail closed。该模式不提供图库、永久保留或重启恢复，仅 `memory` 可声明 PRD Zero-persistence | M1-09、M2-05～M2-07、DEC-021 | PRD v1.0 scope drift：§1.2–1.3、§3.1–3.2、§4、§5/§5.1B、§6.4、§10.1–10.3、§11.2、§18.2、§19.2、§21 |

M2 退出条件：一张 A100 可通过固定 workflow 输出符合编码要求的 768p T2V MP4，进度、取消、异常清理和初步隐私扫描通过；`memory`/`persistent` 两种结果后端的配置边界、完整性、下载、ACK/TTL/DELETE/shutdown/启动孤儿清理和存储故障路径均验证通过。

### 5.3 M3：I2V 与内存输入

目标：输入图片不经过 ComfyUI 默认上传和文件节点，完整实现 I2V。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| M3-01 | 一次性资产 token 与 `PrivateMemoryAssetLoad` | 内部 token 限定 job、asset、worker 和短有效期；成功读取后失效；Worker 直接从 Gateway 内网接口获取字节并解码到内存 | M1-05、M2-02 | §5.1E、§6.2 |
| M3-02 | 图片验证与早释放 | 进行格式、尺寸和解码验证；原始字节在 Worker 成功读取后尽早 best-effort 覆盖并释放；错误路径同样清理 | M3-01 | §6.2、§7.4 |
| M3-03 | I2V 固定 workflow | 建立版本化 I2V 模板和同等强度的字段/节点白名单，不允许外部路径或任意 workflow | M2-03、M3-01 | §8.2 |
| M3-04 | I2V 生命周期清理 | 正常、取消、失败、超时和 Worker 异常路径均清理输入、Prompt、history、中间引用和部分结果 | M2-06、M3-02、M3-03 | §6、§9.2、§10.3 |
| M3-05 | I2V 验证 | 覆盖时长、方向、音频开关、无效图片、摘要错误、取消和故障路径；确认无默认 upload、输入文件、预览或日志残留 | M3-01～M3-04 | §18–19 |

M3 退出条件：I2V 主路径及异常路径通过；图片只经内存资产链路进入 Worker；所有落盘和日志泄露检查通过。

### 5.4 M4：四卡并发与容量控制

目标：把稳定的单卡能力扩展为四个相互隔离的 Worker，并验证主机内存边界。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| M4-01 | 四 Worker 固定绑卡 | Worker0～3 分别绑定 GPU0～3 和 8188～8191 loopback 端口；单 Worker 并发恒为 1；启动后完成预热 | M2-07、M3-05 | §1.3、§5.1D、§8.3 |
| M4-02 | 全局调度与配额 | 实现全局 FIFO、空闲 Worker 优先、队列上限 16、单用户提交上限 8、单 Token 运行上限 4；不自动跨 Worker 重放敏感任务 | M1-07、M4-01 | §9.1、§10.1 |
| M4-03 | 故障隔离与恢复 | 覆盖 Worker 退出、GPU OOM、WebSocket 断开和编码进程失败；单 Worker 故障不影响其他任务；DEGRADED 通过健康检查后才能恢复 | M2-06、M4-01 | §9.2、§15.2、§18.4 |
| M4-04 | 内存水位与清理策略 | 落地 NORMAL/PRESSURE/CRITICAL/EMERGENCY；固定水位阈值和最小安全内存；验证拒绝、缩短 TTL、清理和取消策略；禁止用 swap 兜底 | M1-09、M4-02、DEC-017 | §10.2–10.3 |
| M4-05 | 并发、负载和故障验证 | 覆盖 1/2/4 并发、连续 20 个任务、四个 15 秒任务、多个 READY、慢下载、中断下载、全部水位和失败注入 | M4-01～M4-04 | §18.3–18.4、§19.1 |

M4 退出条件：四卡并发和配额符合预期，单 Worker/OOM/断连故障隔离成立，峰值 RAM/VRAM 与水位阈值有实测证据。

### 5.5 M5：安全加固与发布

目标：完成生产环境加固、隐私证明、完整验收和发布门禁。

| ID | 工作项 | 交付物与完成标准 | 依赖 | PRD |
|---|---|---|---|---|
| M5-01 | 日志脱敏全量审计和安全指标 | 审计并加固 M1 的脱敏基线；仅保留允许字段与聚合标签；错误、traceback、SSE、health、metrics 均不泄露 Prompt、完整 job_id、媒体摘要、路径、workflow 或 metadata | M1-10、M2-07、M3-05、M4-05、DEC-009 | §11.3、§15.1 |
| M5-02 | Fail-closed 启动检查 | swap、core dump、模型 SHA、自定义节点、媒体目录权限、Worker 绑定地址、Gateway 认证和可用主机内存任一不合格即拒绝启动；不得回退到磁盘临时文件 | M2-01、M4-04 | §11.4、§15.2、§17.3 |
| M5-03 | 生产部署和网络加固 | 独立低权限用户；代码/模型只读；受控 tmpfs；systemd/容器沙箱；Gateway 仅私网；Workers 仅 loopback；8188～8191 外部不可达 | M5-02 | §11.1、§17 |
| M5-04 | 全量验证与 22 项验收 | 在 `memory` profile 完成功能 8 项、Zero-persistence 8 项、安全 6 项；`persistent` profile 另完成受控写入范围和删除生命周期矩阵；补充契约、性能、容量、错误码和失败注入证据 | M1-10、M2-07、M2-08、M3-05、M4-05、M5-01～M5-03 | §18–19 |
| M5-05 | 正式客户端 E2E | 使用正式客户端验证创建、上传、提交、事件、下载校验、ACK、取消、过期及错误体验 | M5-04 | §20 M5 |
| M5-06 | 发布物与运维演练 | 固定版本物料清单、部署配置、运维/故障手册；演练 Worker 故障、Gateway SIGTERM、内存压力和数据清理 | M5-03、M5-04 | §8.3、§17、§20 |
| M5-07 | 许可证最终 Gate | 对实际生产地域、主体、部署拓扑和服务场景完成最终签署；保存授权依据但不得把敏感凭据写入仓库 | PRE-02、M5-05 | §2.3、§21 |

M5 退出条件：全部 P0 Gate 关闭、22 项 PRD 验收通过、正式客户端 E2E 通过，并具备可复现部署与合规放行结论。

## 6. P1 增强计划

P1 仅在 P0 发布稳定后启动，并需要独立设计评审。

| ID | 工作项 | 范围与完成标准 | 前置依赖 | PRD |
|---|---|---|---|---|
| P1-01 | HTTP Range 下载 | 定义单/多 Range 行为、206/416、Content-Range、并发读取、TTL 与 ACK 竞态；保持部署所选结果 profile 的安全边界和 `no-store`；补充契约、慢链路及中断恢复测试 | P0-G01～P0-G18 CLOSED | §7.8 |
| P1-02 | 参考视频输入 | 先冻结模式、时长、格式、大小和 API；实现内存上传/解码与固定 workflow；重新测算单任务资产上限、主机 RAM/VRAM、水位及四卡并发；完成隐私与负载回归 | P0-G01～P0-G18 CLOSED | §10.1 |

以下开放项尚未获得优先级，不得直接作为 P1 开发：首尾帧模式、生成时直推客户端、动态 TTL、硬件编码、持久化 aggregate metrics、AI 生成标识。

## 7. 关键依赖与执行顺序

```text
PRE-01 硬件基线 ─┬─→ M1 Gateway/协议 ─→ M2 单卡 T2V ─→ M3 I2V
PRE-03 决策冻结 ─┘                              │
                                                ▼
                                      M4 四卡并发与容量
                                                │
PRE-02 许可证初审 ──────────────────────────────┤
                                                ▼
                                      M5 加固、验收、发布
                                                │
                                                ▼
                                           P1 增强
```

关键约束：

- M2 的 T2V 必须依赖固定 workflow 和匿名 pipe 编码；只有 M2-08 的 Gateway 最终结果后端可按部署配置写入受控目录，输入、Prompt 和中间数据不得落盘。
- M3 的 I2V 必须依赖内存资产上传和一次性内部 token，不能调用 ComfyUI 默认 `/upload/image`。
- M4 必须建立在单卡模型路径和峰值内存已稳定的基础上。
- P0 容量阈值、内存水位和最低安全内存必须根据 1/2/4 并发实测最终冻结。
- PRD Zero-persistence 只在 `memory` profile 验收，且必须覆盖正常、取消、失败、OOM、崩溃、重启和 SIGTERM；`persistent` profile 单独验收写入范围和全生命周期删除，不得用于通过 ZP-02。
- 许可证工作可以并行，但 M5-07 是最终发布硬门禁。

## 8. P0 发布 Gate

| Gate | 发布条件 | 对应任务 | 必需证据 |
|---|---|---|---|
| P0-G01 | 法务许可与部署资格通过 | PRE-02、M5-07 | 适用地域、主体、用途、限制和授权结论 |
| P0-G02 | 硬件与运行时基线冻结 | PRE-01、M2-01 | 版本物料清单、模型 SHA、环境复现记录 |
| P0-G03 | A100 模型路径可用 | M2-01、M2-07 | 质量、耗时、峰值 RAM/VRAM 基准和选型结论 |
| P0-G04 | Gateway 协议闭环 | M1-03～M1-10 | API/SSE 契约测试报告 |
| P0-G05 | 认证和对象级授权成立 | M1-03、M5-04 | 未认证、越权、限流和轮换测试 |
| P0-G06 | 状态机原子且幂等 | M1-04、M1-10 | 状态迁移、重复请求和竞态测试 |
| P0-G07 | 内存资产链路无落盘 | M1-05、M3-01～M3-05 | 上传、解码、错误路径磁盘差分证据 |
| P0-G08 | Workflow 安全边界成立 | M2-03、M3-03、M5-04 | 白名单及恶意字段/节点拒绝测试 |
| P0-G09 | 三个隐私节点完成 | M2-04、M2-05、M3-01 | 节点实现、集成和异常清理测试 |
| P0-G10 | 编码与完整性闭环 | M1-09、M2-05、M2-07、M2-08 | 媒体探测、metadata、两种结果后端的 size/hash/下载/ACK 测试 |
| P0-G11 | 四卡调度和故障隔离 | M4-01～M4-05 | 4 Worker、FIFO、配额、故障恢复报告 |
| P0-G12 | 容量和内存压力受控 | M4-04～M4-05 | 阈值配置与各水位测试报告 |
| P0-G13 | ACK、TTL 和全路径清理达标 | M1-09、M2-06、M2-08、M3-04 | ACK 后≤5 秒 PURGED、TTL 到期后≤30 秒 PURGED、磁盘结果生命周期及异常路径证据 |
| P0-G14 | Zero-persistence 通过 | M1-10、M2-07、M2-08、M3-05、M5-04 | `memory` profile 的 SV-PRIV-001～012 和磁盘/日志/dump 检查；`persistent` 另验受控范围与删除生命周期 |
| P0-G15 | 网络与 OS 加固通过 | M5-02～M5-03 | 端口、权限、swap、core dump 和沙箱验证 |
| P0-G16 | 启动检查 fail-closed | M2-08、M5-02 | 八类启动失败及结果目录、权限、符号链接、排他锁、容量负向测试 |
| P0-G17 | 可观测性无内容泄露 | M2-08、M5-01、M5-04 | 日志、指标、错误、SSE、health 及服务器路径脱敏测试 |
| P0-G18 | 全量验收与客户端 E2E 通过 | M5-04～M5-06 | 22 项验收、负载/故障报告、E2E 记录 |

## 9. P0 验收补充矩阵

除 PRD 第 19 节的 22 项清单外，发布测试必须显式覆盖：

| 类别 | 必测内容 |
|---|---|
| 时效 | ACK 后 5 秒内 PURGED；READY TTL 到期后 30 秒内清理；正常状态事件延迟不超过 2 秒 |
| 生成矩阵 | T2V/I2V × 768×768 × 5/10/15 秒 × 音频开/关 |
| 媒体格式 | H.264、AAC-LC、24fps、32kHz 双声道；音频关闭；敏感 metadata 已移除 |
| 上传 | Content-Length、类型、单图/总量、声明 asset_id、摘要错误、重复上传先清理 |
| 下载与 ACK | size/hash、错误 ACK、重复 ACK、慢下载、中断、TTL 不被无限延长、ACK/TTL/DELETE 竞态 |
| API | Idempotency-Key 冲突、队列满、限流、全错误码、响应脱敏、410/no-store |
| 生命周期 | Prompt 早清除、资产早释放、所有结束路径删除 history 和部分结果 |
| 结果存储 profile | `memory`/`persistent` 只能由部署选择；客户端路径/模式拒绝；受控磁盘原子发布、配额、下载、ACK/TTL/DELETE/失败/取消/shutdown/启动孤儿清理 |
| 内存 | 八项 P0 默认上限；NORMAL/PRESSURE/CRITICAL/EMERGENCY；禁止 swap |
| 故障 | Worker/FFmpeg 被杀、WebSocket 断开、GPU OOM、客户端断网、Gateway 重启、SIGTERM |
| 安全 | health/metrics/log/traceback/SSE 脱敏；Worker 端口不可外访；任意 workflow/路径被拒绝 |
| 启动 | PRD §17.3 的八类失败条件逐项验证为拒绝启动 |
| 可复现性 | 代码、运行时、模型、workflow、自定义节点及配置版本可追踪 |

## 10. 架构决策与关闭点

决策详情和变更历史记录在进度文档；已接受决策的完整语义见 [P0 前置工作记录](./H3_Private_Server_P0_PREFLIGHT.md#4-pre-03p0-架构与范围冻结)。状态 `AMENDED` 表示原决定仅部分被后续决定修订，未修订部分仍有效。

| 决策 ID | 状态 | 当前结论或问题 | 最迟关闭点 |
|---|---|---|---|
| DEC-006 | `AMENDED` | P0 仍使用 Python FastAPI/Starlette 单进程、单 ASGI worker且不引入 Rust；“所有用户态数据仅在 RAM”部分由 DEC-021 修订 | 2026-08-13 经 DEC-021 修订 |
| DEC-007 | `AMENDED` | Worker 仍增量推送，编码和结果后端封存成功后才 READY，生成时直推客户端仍不进 P0；“仅 Gateway RAM 缓冲”部分由 DEC-021 修订 | 2026-08-13 经 DEC-021 修订 |
| DEC-008 | `ACCEPTED` | READY 使用不可延长的 600 秒 hard deadline；压力只可提前，生产水位由 DEC-017 冻结 | 2026-08-12 已关闭 |
| DEC-009 | `PENDING` | 是否允许持久化不含内容的 aggregate metrics；批准前默认不持久化 | M5-01 前 |
| DEC-010 | `ACCEPTED` | 首尾帧模式不进入 P0，也不自动进入 P1 | 2026-08-12 已关闭 |
| DEC-011 | `ACCEPTED` | P0 使用 CPU FFmpeg 受控 pipe；PyAV/硬件编码不自动 fallback | 2026-08-12 已关闭 |
| DEC-012 | `PENDING` | 最终 MP4 是否写入 AI 生成标识；公开输出必须先满足许可证披露 | 发布候选前 |
| DEC-013 | `ACCEPTED` | PURGED 后保留 30 秒 owner-scoped 无内容 tombstone；owner GET=410，未知/无权=404 | 2026-08-12 已关闭 |
| DEC-014 | `ACCEPTED` | FAILED/CANCELLED 净化状态保留 30 秒，用户内容与 history 立即清理 | 2026-08-12 已关闭 |
| DEC-015 | `ACCEPTED` | 外部保持 READY，内部维护 reader；ACK/DELETE/hard TTL 关闭 reader 并清理 | 2026-08-12 已关闭 |
| DEC-016 | `AMENDED` | ACK 仅接收 `size_bytes`；合法但大小不匹配时返回 HTTP 409 `ACK_MISMATCH`，结果保持 READY。SHA-256 仍用于下载完整性校验，但不放入 ACK 请求 | 2026-08-14 经 DEC-022 修订 |
| DEC-017 | `ACCEPTED` | 目标 4×A100 主机采用 cgroup-aware 有效内存：最低 384GiB；可用内存 `≤160/96/64GiB` 分别进入 PRESSURE/CRITICAL/EMERGENCY；恢复需越过 16GiB 滞回并连续 3 个 2 秒采样，每次只降一级。PRESSURE 拒绝 >8MiB 资产并把 READY TTL 单向收紧至 120s；CRITICAL 停止 create/submit 且每次清最早 READY；EMERGENCY 取消 QUEUED 并清所有非运行内容，但不因主机水位取消 RUNNING/ENCODING。采样失败按 EMERGENCY fail closed，swap 不计入容量 | 2026-08-13 M4-04 已关闭；M4-05 复核持续负载安全余量 |
| DEC-018 | `ACCEPTED` | 上传成功回 CREATED，只有显式 `/submit` 能转 QUEUED | 2026-08-12 已关闭 |
| DEC-019 | `ACCEPTED` | M2 保持现有 r560/CUDA 12.6，以显式 FP8 profile 先完成真实跑通；INT8/r580 改为 FP8 不达标或后续优化时的条件候选 | 2026-08-13 已关闭 |
| DEC-020 | `ACCEPTED` | 模型/媒体预热作为固定 workflow 的部署资格验证执行；Gateway 启动只做模型摘要、节点、GPU 与健康 fail-closed 检查，不在启动期生成合成媒体。首单冷加载与任务后隐私清理耗时纳入基准 | 2026-08-13 已关闭 |
| DEC-021 | `ACCEPTED` | Worker 增量推送最终编码 MP4；结果后端封存成功后才 READY，生成时不直推客户端。后端采用部署级 `memory`（默认）/`persistent`；仅最终编码结果可进入专用受控目录，客户端不可选模式/路径；输入、Prompt、中间数据仍只驻 RAM/VRAM；ACK/TTL/DELETE/失败/取消/shutdown/下次启动均清理，不恢复任务或提供历史；仅 `memory` 具 Zero-persistence 声明。该决定修订 DEC-001/DEC-006/DEC-007 的纯 RAM 结果介质部分，其余隐私威胁模型和技术栈结论继续有效 | 2026-08-13 已关闭 |
| DEC-022 | `ACCEPTED` | v1 客户端连接统一使用 HTTPS；capabilities 使用 `audio_supported`、`ready_ttl_seconds`、`server_version` 和 `limits`；公开分辨率仅 `768×768`，create 继续使用 `width`/`height`；T2V 返回空 assets，I2V 由服务端生成 asset_id 并返回 assets；ACK 请求仅含 `size_bytes`、响应仅含 `job_id/state`；DELETE 成功为 204 | 2026-08-14 用户确认客户端契约 |

## 11. 完成定义（Definition of Done）

任务只有同时满足以下条件才能标记为 `DONE`：

1. 任务定义的实现和配置已存在，并经过评审。
2. 正向、错误和必要的并发路径均有自动化或可重复验证。
3. 已检查 `memory` profile 的 Zero-persistence，以及所有模式的日志脱敏、认证授权和资源清理影响。
4. 除 M2-08 明确批准的受控最终 MP4 目录外，没有以文件 I/O、关闭安全检查或扩大日志内容作为临时降级方案。
5. 进度文档中附有脱敏证据，例如 commit、PR、测试报告或配置路径。
6. 相关文档、测试和版本物料清单已同步。

里程碑完成不以任务百分比单独判断；必须满足该里程碑退出条件。MVP 发布必须同时满足 M1～M5 退出条件和 P0-G01～P0-G18。

## 12. 计划维护规则

- 本计划中的 ID 永久稳定；任务拆分使用后缀或新编号，不重编号历史项。
- 新需求先判断是否阻塞 MVP，再决定 P0/P1；优先级变更需写明原因、批准人和日期。
- P0 新增或删除必须同时更新 Gate、验收矩阵、进度分母和变更日志。
- P1 开工前必须重新验证不会扩大已批准的持久化内容范围、RAM/VRAM 峰值或攻击面风险。
- 日期、负责人和发布目标在资源确定前统一写 `TBD`，不使用未经确认的估算。
- 计划和证据不得记录 Prompt、Token、完整 job_id、原始文件名、媒体/hash、完整 workflow、敏感路径或 traceback。

## 13. 计划变更日志

| Change ID | Date | Change | Reason | Impact | Approved by |
|---|---|---|---|---|---|
| PLAN-CHG-001 | 2026-08-13 | M2 当前运行时基线改为现有 r560/CUDA 12.6 + FP8 先跑通；INT8/r580 改为条件性优化候选 | 用户明确要求保持现有驱动并优先跑通 | 不改变 P0/P1、任务数或 M2 退出条件；M2-01 的完成证据改为 FP8 真实基准与选型结论，不再以前置驱动升级或 INT8 A/B 为必需条件 | User |
| PLAN-CHG-002 | 2026-08-13 | 新增 P0 `M2-08`：最终 MP4 可由部署选择默认 RAM 或受控磁盘结果缓存 | 用户明确要求输入、Prompt 和中间帧保持纯内存，仅最终 MP4 可选择落盘 | M2 从 7 项增至 8 项，产品任务分母从 34 增至 35；`memory` 保持原 PRD Zero-persistence，`persistent` 是明确的非 Zero-persistence profile；18 个 Gate 和 PRD 22 项数量不变，但验收 profile 分流；形成 DEC-021 | User |
| PLAN-CHG-003 | 2026-08-13 | 冻结 M4-04 / DEC-017 的 4×A100 主机内存水位、滞回和动作 | M4-04 实施要求将 PRD 的定性水位转为可配置、可测试的生产基线 | 不改变任务、优先级、分母或 Gate 数；M4-05 仍需用持续负载复核安全余量，任何阈值修改须追加决策记录 | Codex（实施与验证） |
