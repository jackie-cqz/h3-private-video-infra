# H3 私有视频生成服务端——P0 前置工作记录

> 文档版本：v1.0  
> 文档状态：Completed with follow-up actions  
> 执行日期：2026-08-12  
> 需求基线：[H3_Private_Server_PRD.md](./H3_Private_Server_PRD.md) v1.0 Draft  
> 优先级计划：[H3_Private_Server_PRIORITY_PLAN.md](./H3_Private_Server_PRIORITY_PLAN.md) v1.0 Draft  
> 进度记录：[H3_Private_Server_PROGRESS.md](./H3_Private_Server_PROGRESS.md)  
> 证据范围：脱敏的环境盘点、许可证初审和架构决策；不包含 Token、IP、主机名、用户名或用户内容

---

## 1. 执行结论

| ID | 前置工作 | 状态 | 结论 |
|---|---|---|---|
| PRE-01 | 部署、硬件和运行时基线 | `DONE` | 基线盘点已完成；4×A100 40GB 和约 504GiB RAM 已验证。当前环境仍有 swap、存储和运行时整改项，不代表生产环境已就绪 |
| PRE-02 | 许可证与部署资格初审 | `DONE` | 基于“中国大陆服务器、中国大陆使用主体、私人研究/内部使用”的事实，当前使用初审为有条件可行；最终发布 Gate 继续保持 OPEN |
| PRE-03 | P0 架构与范围冻结 | `DONE` | 已冻结 P0 技术栈与范围，并提前关闭 M1 生命周期协议所需决策；生产容量和模型质量阈值保留给 M2/M4 实测 |

前置工作完成意味着可以启动 `M1-01`，不意味着系统可以进入生产或开始真实 H3 推理。M2 仍需要模型、ComfyUI、运行时依赖和版本物料，M5 仍需要生产加固与最终许可证复核。

## 2. PRE-01：部署、硬件和运行时基线

### 2.1 核查方法

使用只读系统命令核查 GPU、CPU、RAM、swap、操作系统、存储、运行时、编码器、core dump、网络工具和仓库资产。GPU 查询在取得只读权限后通过 `nvidia-smi` 完成；用户同时确认目标主机为 4×A100 40GB。

### 2.2 已验证硬件

| 项目 | 基线事实 | 结论 |
|---|---|---|
| GPU | 4×NVIDIA A100-SXM4-40GB，每张 40960MiB，Compute Capability 8.0 | 符合 PRD 的 4×A100 40GB 前提 |
| NVIDIA 驱动 | 560.35.05；驱动报告 CUDA compatibility 12.6 | 已记录，M2 必须与 PyTorch/CUDA/量化内核联合锁版 |
| CPU | 2 sockets × 12 cores × 2 threads，共 48 logical CPUs；Intel Xeon Silver 4310 | 已记录；编码容量仍需 M2/M4 实测 |
| 主机内存 | 540,694,863,872 bytes，约 503.56GiB | 高于 PRD 建议的 384GB；生产安全阈值仍由 DEC-017 实测确定 |
| Swap | 2GiB，核查时已有约 1.46GiB 被使用 | **不符合 P0 要求**；生产启动前必须关闭并验证使用量为 0 |
| 当前工作卷 | ext4，约 9.02TiB，核查时使用率约 93%，剩余约 642GiB；底层为旋转磁盘 | 不符合 PRD 的模型存储 NVMe 前提，且空间水位偏高 |
| 其他本地 SSD | 发现约 447GB 非旋转 SSD | 容量和接口是否满足模型存储尚未确认；不得假定其为合格 NVMe |

### 2.3 已验证系统与工具

| 项目 | 当前基线 | 后续要求 |
|---|---|---|
| OS | Ubuntu 20.04.6 LTS，Linux 5.4.0-150，x86_64 | M2/M5 锁定并验证生产支持矩阵 |
| Python | 3.13.11 | 尚未验证 ComfyUI/PyTorch 兼容性；M1/M2 使用锁定的项目环境，不直接沿用系统 Python |
| CUDA toolkit | 本机 `nvcc` 10.1，与驱动报告的 CUDA 12.6 compatibility 不一致 | M2 必须安装或使用隔离的、与 PyTorch/ComfyUI 匹配的固定版本；禁止混用 |
| FFmpeg | 4.2.7；具备 libx264、h264_nvenc 和 AAC encoder | 现有 CPU H.264/AAC pipe smoke test 通过；M2 仍需固定构建和完整参数 |
| 容器/服务 | Docker 24.0.2、systemd 245 可用；Podman、uv、Poetry 未发现 | M1 决定依赖工具，M5 决定最终 systemd/容器部署方式 |
| Python 包 | FastAPI、Starlette、Uvicorn、Torch、PyAV、ComfyUI、comfy-kitchen 均未安装 | 符合空仓库基线；由 M1/M2 安装并锁定，不使用系统级漂移依赖 |
| CPU core dump | 当前 shell `ulimit -c` 为 0 | 当前会话符合；M5 仍需用 systemd `LimitCORE=0` 和负向测试保证生产配置 |
| CUDA core dump | 未发现 `CUDA_ENABLE_COREDUMP_ON_EXCEPTION` 被设置 | 当前符合；M5 启动检查必须持续验证 |
| VPN 工具 | Tailscale 客户端可用；WireGuard 命令未发现；连接/服务状态未在本次核查中确认 | M5 选择并验证实际私网边界 |
| Worker 端口 | 未发现 8188～8191 监听 | 当前没有 Worker；M2/M4 启动后必须仅监听 loopback |

### 2.4 仓库与模型资产

核查时仓库只有需求和计划类 Markdown 文档，不存在以下交付物：

- 应用代码和依赖锁文件；
- ComfyUI 安装或固定 commit；
- H3、Qwen3-VL、Video VAE、Audio VAE 模型文件及 SHA-256 清单；
- T2V/I2V workflow JSON；
- 三个自定义隐私节点；
- 自动化测试、部署配置或运行证据。

这些缺失项符合项目尚未启动的事实，不影响 PRE-01“完成盘点”的状态，但分别属于 M1、M2、M3 和 M5 的交付范围。

### 2.5 FFmpeg 内存输出可行性烟雾测试

使用合成的 64×64、24fps 视频和 32kHz 双声道静音音频，通过 stdin/filter 输入、stdout 输出，并使用 fragmented MP4 参数执行了短时编码。命令正常退出并输出 2542 bytes，证明当前 FFmpeg 构建具备最小的非 seekable H.264/AAC MP4 pipe 能力。

该结果仅是工具链烟雾测试，不代表 H3 帧规模、15 秒音视频、metadata 清理、兼容性、CPU/RAM 或并发性能已经通过。

### 2.6 环境整改项

| Finding ID | 事项 | 严重性 | 归属 | 关闭条件 |
|---|---|---|---|---|
| PF-01 | Swap 已启用且正在使用 | Release blocker | M5-02/M5-03 | 生产主机 swap 关闭，启动检查和负载测试中使用量始终为 0 |
| PF-02 | 当前工作卷是高使用率旋转磁盘，没有已确认的合格 NVMe 模型卷 | M2 prerequisite | PRE-01 follow-up/M2-01 | 选择容量足够的本地持久化 NVMe，仅保存模型、代码和依赖，并记录挂载与权限基线 |
| PF-03 | 驱动 CUDA compatibility 与系统 nvcc 版本不一致 | M2 prerequisite | M2-01 | 固定并验证 Python、PyTorch、CUDA、ComfyUI 和量化内核组合 |
| PF-04 | 模型、workflow、ComfyUI 和项目依赖均不存在 | Expected/M2 prerequisite | M1-01/M2-01 | 获取批准版本，核验 SHA-256，并形成版本物料清单 |
| PF-05 | VPN 连接和最终网络边界尚未验证 | Release prerequisite | M5-03 | Gateway 私网可达、Worker 仅 loopback、外部无法访问 8188～8191 |
| PF-06 | FFmpeg 版本尚未固定，真实负载能力未知 | M2 prerequisite | M2-05/M4-05 | 固定构建与参数，完成格式、音画同步、资源和并发测试 |

## 3. PRE-02：H3 许可证与部署资格初审

### 3.1 审查基线

审查日期为 2026-08-12，使用 MiniMaxAI 官方 Hugging Face 仓库：

- 模型仓库：<https://huggingface.co/MiniMaxAI/MiniMax-H3>
- LICENSE：<https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE>
- 固定提交 LICENSE：<https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/939557dc319dd91227e30195a763f272ba7f8765/LICENSE>
- 官方许可证问答：<https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/docs/QA-about-License.md>
- 受限地区授权申请：<https://platform.minimax.io/h3-license>

审查时官方仓库 `main` commit 为 `939557dc319dd91227e30195a763f272ba7f8765`，仓库最后更新时间为 2026-08-11T09:06:41Z。LICENSE 标注发布日期/许可日期为 2026-08-02。

完整性摘要：

```text
LICENSE SHA-256:
59b99642b95ea21630e311198ddbfffbfe05aadba0c2f5d884cbdf4efcc90f44

docs/QA-about-License.md SHA-256:
c39dcfc5dc3e546918509b57709db826a9b1945311bffaa01e80501101b8abe4
```

摘要只用于证明本次审查的文本版本，不代表未来许可证不会变更。

### 3.2 使用事实

以下事实由用户于 2026-08-12 确认：

| 项目 | 已确认事实 |
|---|---|
| 服务器所在地 | 中国大陆 |
| 使用主体所在地 | 中国大陆 |
| 使用目的 | 私人研究、内部使用 |
| 外部服务 | 当前不向第三方提供 |
| 权重分发 | 当前不向第三方分发 |

本结论以授权用户、操作人员和输出的访问/使用也保持在许可证适用地域内为条件。

### 3.3 条款核对与初审结论

| 许可证主题 | 官方条款事实 | 对当前计划的初审判断 |
|---|---|---|
| 地域 | Applicable Territory 为全球，但排除欧盟、英国、韩国和美国 | 中国大陆不在列出的 Excluded Territories 中，当前服务器和主体地域满足基础地域范围 |
| 受限地域 | 在排除地域使用开源权重需另行申请正式授权；官方 API 与开源权重采用不同地域策略 | 任何服务器迁移、跨境操作、外部用户或输出使用涉及排除地域时，必须停止并重审/申请授权 |
| Hosted Services | API、Web 或其他电子/远程方式均属于 Hosted Services | 本系统在技术上属于远程服务；当前仅限同一使用主体内部，不能因此忽略用户约束和 AUP 告知 |
| 用户约束 | 提供访问前，必须让接收者/用户受不低于许可证第 V 节和 Exhibit A 的可执行条款约束，并通知限制 | 上线前需建立内部可接受使用规则、授权用户确认和访问控制；由 M5-07 最终核验 |
| 对外第三方服务 | 向第三方提供生成服务时，需要合理、相称、持续测试的安全和知识产权防护、举报、调查/下架与重复违规者处置机制 | 当前不向第三方开放，因此该增强义务当前不触发；一旦对外开放必须重审 PRD 和控制范围 |
| 商业门槛 | 商业产品/服务年收入超过 2000 万美元时，需事先取得 MiniMax 书面授权；商业 UI 需显著展示 `MiniMax H3` | 当前陈述为私人研究/内部使用，不按对外商业产品放行；任何商业化或收费变化触发重审 |
| 输出与衍生使用 | MiniMax 不主张输出权利，但输出仍受地域、AUP 和第三方权利约束；不得用输出改进 H3/其衍生模型以外的其他 AI 模型 | 内部输出仍必须遵守 AUP、知识产权和地域限制；不得作为其他模型训练/改进数据 |
| 公开内容披露 | AUP 要求向公共环境发布机器生成内容时清晰、显著披露其为机器生成 | 当前内部使用不等于公开发布；未来对外发布输出时必须增加披露流程 |
| 其他组件 | LICENSE 说明 H3 encoder 使用 Apache-2.0 的 Qwen3-VL-32B | M2 物料清单必须同时保留和核对所有第三方组件许可证 |

初审结果：`CONDITIONAL_PASS`。在已确认的地域、主体和私人研究/内部用途不变，且落实内部 AUP、访问控制、地域限制和禁止再分发的前提下，可以继续进行 P0 开发。

这不是正式法律意见，也不是 MiniMax 的书面授权。`P0-G01`、`RG-01` 和 `M5-07` 仍保持 OPEN，发布前须针对实际部署、实际用户和届时许可证版本完成最终复核。

### 3.4 必须重新审查的触发器

发生以下任一变化时，当前初审结论立即失效：

- 服务器、运维人员、授权用户或输出访问/展示进入欧盟、英国、韩国或美国；
- 从内部使用变为向第三方、客户、合作方或公众提供 API/Web 服务；
- 出现收费、商业产品集成或其他主要用于商业利益的用途；
- 分发模型权重、修改后的模型、推理代码包或相关产品；
- 使用 H3 输出训练或改进其他非 H3 衍生模型；
- 对外公开发布输出，却没有机器生成内容披露；
- MiniMax 更新 LICENSE、Acceptable Use Policy 或地域范围；
- 实际使用涉及高风险领域、违法内容、第三方知识产权或 AUP 禁止用途。

## 4. PRE-03：P0 架构与范围冻结

### 4.1 已接受决策

| Decision | 状态 | 冻结结论 | 主要影响 |
|---|---|---|---|
| DEC-006 | `ACCEPTED` | P0 使用 Python FastAPI/Starlette、单 Gateway 进程、单 ASGI worker；Registry、队列、资产和结果都在该进程 RAM；不引入 Rust | M1 可直接建立单进程内存模型；上传使用原始 ASGI stream，禁止 multipart/UploadFile spool |
| DEC-007 | `ACCEPTED` | P0 编码完成并校验后才进入 READY 和允许下载；Worker 可增量推送 chunks，Gateway 使用 chunk 集合累计，不为拼接再复制完整结果 | 客户端断线不影响生成；生成时直推客户端不进入 P0 |
| DEC-008 | `ACCEPTED` | READY 使用单调时钟 hard deadline=`ready_at+600s`，访问不延长；压力只能提前 effective deadline；到期原子禁止新下载并取消活跃流，30 秒内 PURGED | M1 使用 fake clock 测试；生产压力阈值留给 DEC-017 |
| DEC-010 | `ACCEPTED` | 首尾帧模式不进入 P0，也不自动归入 P1；P0 仅 T2V 和单图 I2V | capabilities、API、workflow、资产预算和验收均不加入首尾帧字段 |
| DEC-011 | `ACCEPTED` | P0 默认 CPU FFmpeg 子进程，受控 pipe 输入、stdout 输出非 seekable 兼容 MP4/fMP4；PyAV 和硬件编码均不自动 fallback | M2 固定 FFmpeg build/参数，并验证 CPU/RSS、同步、metadata 和兼容性 |
| DEC-013 | `ACCEPTED` | PURGED 后保留 30 秒 owner-scoped 无内容 tombstone；owner 的 job/result GET 返回 410 `JOB_EXPIRED`；重复 ACK 返回 PURGED，重复 DELETE 返回 204；未知/无权统一 404 | 同时满足幂等、410 语义和防枚举；tombstone 不保留 size/hash/错误详情或用户内容 |
| DEC-014 | `ACCEPTED` | FAILED 和运行中取消形成的 CANCELLED 只保留净化状态、稳定错误码和授权元数据 30 秒；用户内容和 Worker history 立即清理，随后转 PURGED | 明确“可查询终态”和“内容立即清理”是两件事 |
| DEC-015 | `ACCEPTED` | 外部状态保持 READY，不增加持久 DOWNLOADING 状态；内部维护 reader refcount/cancellation token；允许受限的多个从头下载；ACK/DELETE/hard TTL 原子关闭 reader 并清理 | M1 必须测试慢读、断线、多 GET 与 ACK/TTL/DELETE 竞态；下载不延长 hard TTL |
| DEC-016 | `ACCEPTED` | 新增 `ACK_MISMATCH`，HTTP 409；格式错误仍为 422；匹配失败不回显/记录摘要、不销毁结果，允许在 TTL 内重试 | M1 API 契约和后续 PRD 错误码表需同步 |
| DEC-018 | `ACCEPTED` | create 后为 CREATED；上传原子进入 UPLOADING；成功校验后 slot verified 且回到 CREATED，绝不自动排队；可恢复上传错误清 buffer 后回 CREATED；只有显式 `/submit` 才能转 QUEUED | 解决状态图与“仅 submit 后排队”的歧义；无资产 T2V 也必须显式 submit |

### 4.2 保留待决事项及角色 owner

| Decision | 状态 | 默认安全行为 | Role owner | 最迟关闭点 |
|---|---|---|---|---|
| DEC-009 | `PENDING` | 在批准前不持久化 aggregate metrics；开发期使用内存或临时、无内容指标 | Security/Observability | M5-01 前 |
| DEC-012 | `PENDING` | 内部结果不额外写 AI 标识；任何对外发布必须先满足许可证披露和业务政策 | Product/Compliance | Release Candidate 前 |
| DEC-017 | `PENDING` | 使用 PRD 的开发基线；生产模式在阈值未配置/未验收时 fail closed | Platform/Runtime + ML/Product | M2-01 关闭模型部分；M4-04 关闭容量/水位部分 |

DEC-017 只冻结方法，不虚构生产数值：

- 使用 cgroup-aware 的有效内存预算；
- 四级水位、进入/退出阈值、滞回、去抖、压力 TTL 和动作全部配置化；
- ML/Product 定义固定质量测试集和质量门槛；
- Platform/Runtime 在单卡、1/2/4 并发、四个 15 秒任务、READY 堆积、慢下载和连续 20 任务下记录延迟、CPU、RSS、RAM 和 VRAM；
- 未通过目标主机实测前，512MB 结果上限、600 秒 TTL、队列 16 等只称为开发基线，不称为生产安全容量。

### 4.3 M1 启动判定

`PRE-01`、`PRE-02` 和 `PRE-03` 均已形成证据，`DEC-006`、`DEC-010` 及 M1 状态/生命周期决策已关闭，因此 `M1-01` 可以开始。

以下事项不阻止 M1 脚手架和 Mock Worker 开发，但在对应里程碑前必须关闭：

- PF-02～PF-04：M2 真实 H3 集成前；
- DEC-017 模型部分：M2-01；
- PF-01、PF-05、P0-G01：M5 发布前；
- DEC-017 容量部分：M4-04。

## 5. 证据边界

- 本记录只保存硬件规格、软件版本、状态和摘要，不保存 IP、MAC、主机名、用户名、Token 或服务凭据。
- 未将完整 LICENSE 副本写入仓库，避免本地副本被误认为持续最新；使用固定提交 URL 和 SHA-256 提供可追踪性。
- 所有系统检查都是 2026-08-12 的时间点快照；安装、升级或部署变化后应重新执行相关检查。
- 环境盘点 `DONE` 表示信息收集完成，不表示每项生产要求已经满足。
