# Weyra 项目演进与更新报告

**维护基线**：`0.1.4` · **最新更新**：2026-12-08 · **定位**：面向持续演进的公开里程碑与架构变更记录

> 本文档按时间线汇总 Weyra 自立项以来的核心架构演进、关键修复与验证口径，供后续版本更新持续追加。技能演进机制与 Aider Polyglot 逐语言评测细则见专篇 [技能演进技术报告与评测](skill-evolution.md)。

---

## 演进总览

| 阶段 | 时间 | 关键提交 / PR | 核心演进内容 |
| --- | --- | --- | --- |
| **Phase 1 · 核心运行时成型** | 2026-10-16 ~ 10-28 | `8a8f14e` → `2b6357a` → `69ca779` | 建立 ReAct 主循环、SQLite Session Tree DAG、双队列、结构化压缩、两阶段预算及有界技能重放校验 |
| **Phase 2 · 执行边界与应用发布** | 2026-11-03 ~ 11-16 | `3161933` → `f649c8b` | 收敛 `PreparedStep` 与不可变工具快照、六个独立领域投影与 SQLite v2、`GoalRef` CAS、多文件 Patch 与 Textual TUI 发布 |
| **Phase 3 · 五语言编码评测冻结** | 2026-11-21 ~ 11-25 | PR `#1`–`#5` (`fe4e586` · `ed136fa` · `2d28829`) | 冻结 Aider Polyglot 五语言 168 有效配对评测（72.62% vs 65.48%，修复率 60.98% vs 50.41%，Token −13.66%）与离线复算脚本 |
| **Phase 4 · 技能演进重构与只读审计** | 2026-11-26 ~ 11-29 | `d5f5c86` → `6cada82` → `139621c` | 引入固定版本 SkillOpt / SkillDiff 移植模块，收敛自研技能核心（−30.0%），落地 `**[FOCUS]**` 护栏、`/<skill-name>` 显式调用、验证错误隔离与 SQLite 只读轨迹审计 |
| **Phase 5 · 分支摘要与记忆系统修复** | 2026-12-02 ~ 12-03 | `3a85c5b` · `d83755b` | 新增 `/branch` 离开路径摘要与恢复卡片，改进记忆召回、证据溯源、后台复盘与并发写入，并补齐终端取消和旧版读取兼容 |
| **Phase 6 · 技能验证发布与先验识别** | 2026-12-03 | [`83785fe`](https://github.com/WenYuecheng/Weyra/commit/83785feb32995257ac4778cf6179be74c3e0bc84) | 固定维护目标和候选字节，收紧晋升门禁与发布恢复，加入有界决策历史和 SkillDiff 标注预览 |
| **Phase 7 · 技能级回归与发布复核** | 2026-12-04 ~ 12-06 | [`77ecde5`](https://github.com/WenYuecheng/Weyra/commit/77ecde5bc8bb1e0ef987e60d1dd5e5737399b5d4) · [`6e1f89f`](https://github.com/WenYuecheng/Weyra/commit/6e1f89f0178279373f15393f4aad08a86765d4f0) · [`72be2da`](https://github.com/WenYuecheng/Weyra/commit/72be2da) | 冻结技能级开发与验证窗口，发布前复核证据，接入公开原生判题入口，并支持以人工重建用例验证原候选 |
| **Phase 8 · 双路径技能演进重构** | 2026-12-07 | [`808bc50`](https://github.com/WenYuecheng/Weyra/commit/808bc50) · [`58f1a99`](https://github.com/WenYuecheng/Weyra/commit/58f1a99) · [`48ce008`](https://github.com/WenYuecheng/Weyra/commit/48ce008) | 分离 `maintenance`（默认）与 `optimization` 双路径；支持空清单 `init-manifest` 与零预设新技能创建；移除 `2/4` 题上限，落地 fail-fast 修复、干净业务级 `known_baseline_failures`、全清单 `test` 防泄漏与发布锁全量回归防跳过复核 |
| **Phase 9 · 技能演化 TUI 可视化审批闭环** | 2026-12-08 | [TUI 审批闭环](skill-evolution.md#tui-可视化审批闭环) · [Service/TUI/E2E 回归](../tests/test_skill_review_service.py) | 零算法改动封装完整 TUI 审批闭环：单次优化器调用可选 `suggested_acceptance` 预填、独立 Session/Budget 验证队列、锁内 OCC 与严格权限门禁、非阻塞建议卡片、`SkillReviewModal`（红/绿 Diff、预计范围、四选一互斥验收、回放重建）、可展开逐题证据表与 4 场景离线演示 |

---

## 分阶段演进记录

### Phase 1 · 核心运行时与技能维护原型（2026-10-16 ~ 10-28）

- **关键提交**：`8a8f14e`、`8d993b6`、`2b6357a`、`0c63bd9`、`69ca779`
- **架构落地**：
  - 构建基于 Python `asyncio` 的依赖注入式 ReAct 循环、Steering / Follow-up 双队列与协作式取消。
  - 采用 SQLite WAL 不可变事件树（Session Tree DAG）管理会话、大对象 SHA-256 CAS 存储与中断恢复。
  - 落地 8 节检查点上下文压缩、8 KiB 工具结果中间修剪、Fail-Closed 两阶段预算（Token / 调用次数 / 人民币）与配置/凭据分离（`weyra.toml` / `.env`）。
  - 实现 `SKILL.md` 快照与资源指纹、局部编辑、版本归档发布，并在 `69ca779` 补齐用户原任务快照、有界重放与验证缓存。

### Phase 2 · 步骤治理、领域投影与应用层发布（2026-11-03 ~ 11-16）

- **关键提交**：`3161933`、`4a5c943`、`f649c8b`
- **架构落地**：
  - **步骤与工具准入收敛**：`PreparedStep` 绑定每步的模型、工具快照、`step_id` 与 `request_series_id`；不可变 `ToolRegistration` 支持条件工具与统一 `ToolExecutionPipeline`，审批后重检策略并确保取消/失败时先排干已启动工具。
  - **独立领域投影与 SQLite v2**：将会话状态拆分为 `messages`、`model`、`queues`、`goal`、`children`、`latest` 六个独立 `ProjectionUnit`（`projection_units` 表），支持按水线增量恢复与冷会话只读查询（`?mode=ro`）。
  - **目标 CAS 与多文件 Patch**：`GoalService` 以 `GoalRef(goal_id, revision)` 做事务 CAS；可选 Codex 风格多文件 `apply_patch`（默认关闭）支持预检与逐操作状态报告。
  - **应用发布**：公开 `WeyraAppService` 应用服务、流式 CLI、Textual TUI 与离线验证脚本 [`scripts/verify_source.py`](../scripts/verify_source.py)。

### Phase 3 · 五语言编码评测冻结与复算（2026-11-21 ~ 11-25）

- **关键提交 / PR**：PR `#1` (`a1f9ea0`)、PR `#2` (`298e870`)、PR `#3` (`c5e3eb1`)、PR `#4` (`fe4e586`)、PR `#5` (`ed136fa`)、`2d28829`
- **核心进展**：
  - 修复并收紧评测判题、超时计分、公开测试诊断保留及基线复用指纹校验；在 `9db39ab` 撤回早期不稳定榜单后，于 `ed136fa` 冻结并公开五语言（Python / Go / Rust / C++ / Java）Aider Polyglot 配对评测。
  - 冻结的 `309acfb` 运行时使用 GLM-5.3-Flash、最多两次提交及无网络 Docker 判题。168 组最终有效配对上，Weyra 通过 **122/168（72.62%）**，基线通过 **110/168（65.48%）**，净胜 12 题，配对检验 `p = 0.119`。首轮失败后的修复率分别为 **75/123（60.98%）** 和 **61/121（50.41%）**。最终有效配对的实际 Token 用量低 **13.66%**，计量口径见技能演进报告。
  - 公开冻结协议 [`benchmarks/polyglot/protocol.json`](../benchmarks/polyglot/protocol.json)、提示策略 [`benchmarks/polyglot/policy.py`](../benchmarks/polyglot/policy.py)、逐题判定 [`benchmarks/polyglot/results.csv`](../benchmarks/polyglot/results.csv) 与离线复算脚本 [`benchmarks/polyglot/report.py`](../benchmarks/polyglot/report.py)。

### Phase 4 · SkillOpt / SkillDiff 演进重构与只读审计（2026-11-26 ~ 11-29）

- **关键提交**：`d5f5c86`、`6cada82`、`50f11f0`、`93da012`、`139621c`
- **核心进展**：
  - 引入固定版本的 Microsoft SkillOpt 和 SkillDiff 移植实现。按 `2d28829`、`50f11f0` 两个历史快照的同一统计口径，自研技能核心从 3,386 行收敛至 2,369 行（−30.0%）。 [SkillOpt 移植模块](../weyra/skillopt_vendor) · [SkillDiff 移植模块](../weyra/skilldiff_vendor)
  - 统一标准技能目录发现优先级、`<available_skills>` 摘要披露、`skill` 工具按需加载与任务正文/行首 `/<skill-name>` 显式调用（`139621c` 补齐行首显式调用路由与单用例验证异常隔离，防止部分失败中断其余缓存复用）。
  - 新增零 API 可靠性基准 [`benchmarks/reliability/run_suite.py`](../benchmarks/reliability/run_suite.py)（6/6 故障注入、30 轮连续演进保留 4/4 `**[FOCUS]**` 专家条款、0 次裁判调用、46/96 缓存命中）与 SQLite `?mode=ro` 只读轨迹审计 [`weyra/trace_audit.py`](../weyra/trace_audit.py)。
  - 详见专篇 [技能演进技术报告与评测](skill-evolution.md)。

---

### Phase 5 · 分支摘要与记忆系统修复（2026-12-02 ~ 12-03）

- **关键提交** `3a85c5b`（功能与回归）及 `d83755b`（项目演进报告）

长会话能把离开路径上的探索结论带到目标分支。项目记忆在写入时记录原文来源，在召回时重查条目版本，并通过文件锁协调并发写入。

#### 5.1 `/branch` 离开路径摘要

- **改进原因**：此前 `SessionStore.branch()` 仅切换活动叶节点并记录 `branch` 审计事件；在分支 A 查明的失败原因与约束回到较早分支 B 后，模型沿 B 父链恢复上下文时会丢失 A 上的探索结论。
- **实现机制**：
  1. **共同祖先裁剪取材**：`/branch [record]` 校验目标记录存在且不处于未闭合工具批次，沿当前叶节点回溯至与目标分支的最近共同祖先或 `/clear` 边界，仅抽取用户指令与助手正文，同时过滤记忆负载。 [`weyra/session.py`](../weyra/session.py) · [`weyra/session_commands.py`](../weyra/session_commands.py)
  2. **预算受控的压缩路由摘要**。经筛查的正文摘录交给 `compression` 路由，提示模型最多写 4 条要点。输入估算上限为 4,096 Token，输出上限为 384 Token，会按路由容量继续收紧。请求不声明工具，输入和生成结果均筛查可识别的凭据与指令覆盖文本。 [摘要请求](../weyra/core/branch_summary.py) · [分支调度](../weyra/coding/agent.py)
  3. **事务落盘与双视图恢复**。同一 SQLite 事务写入 `branch` 与 `branch_summary`，其中摘要事件允许旧版读取器跳过。`messages` 投影单元升到版本 2，后续模型接收带来源标识的参考消息，TUI 恢复「分支摘要」卡片。 [事件定义](../weyra/event_schema.py) · [消息投影](../weyra/projections.py) · [历史卡片](../weyra/presentation.py)
  4. **跳过、降级与取消**。`--no-summary` 或没有合适的正文时直接切换。模型失败、预算不足或输出无效时，命令提示摘要不可用并继续切换。生成期间可通过 `/cancel` 或 TUI 的 `Ctrl+C` 取消，原分支保持活动且无新增分支记录，已发起的模型调用仍会按运行时规则结算。 [CLI](../weyra/main.py) · [TUI](../weyra/tui/app.py) · [应用服务](../weyra/service.py)

#### 5.2 记忆系统修复与证据溯源闭环

- **修复前的问题**：记忆库按文件名前 200 条截取交给辅助模型导致高分条目漏召回；辅助模型超时丢失本地匹配、维护预算耗尽阻断主轮次；同轮修改/删除记忆后旧注入与搜索结果仍滞留模型视图；关闭记忆后入口与资源加载仍暴露记忆；同名并发写存在版本与正文串扰；模型 `memory_save` 可写入任意无证据内容并回显正文；缺少自动化后台记忆产出路径。
- **核心改动**：

| 维度 | 实现要点 | 对应源码 |
| --- | --- | --- |
| **增量 BM25 候选与安全降级** | 单次目录快照按文件状态增量读取、按内容哈希复用分词，取 BM25 正分前 200 条交辅助模型（5 条上限、8 秒超时）；无正分跳过模型，超时/错误/预算不足降级回本地排名，合法 `[]` 放弃注入，结束后重验版本与哈希，召回原因写入 `memory_recall`。 | [`weyra/memory.py`](../weyra/memory.py) · [`weyra/frontmatter.py`](../weyra/frontmatter.py) · [`weyra/coding/lifecycle.py`](../weyra/coding/lifecycle.py) |
| **模型视图实时过滤** | 会话桥接层按项目路径、名称、版本和哈希重查可见性。有效的 `memory_search` 沿用已脱敏或修剪的工具结果。失效的结果提示重搜并保留工具配对，失效的自动注入从模型视图移除。历史 `memory_save` / `memory_delete` 仅保留脱敏回执或状态，省略调用参数。压缩和分支摘要过滤直接记忆负载。 | [`weyra/coding/session_bridge.py`](../weyra/coding/session_bridge.py) · [`weyra/core/context.py`](../weyra/core/context.py) |
| **全局开关与按需加载** | `--no-memory` 关闭记忆目录初始化、记忆工具、`/memory` 命令和历史记忆上下文。`--memory-nudge-interval` 单独控制后台复盘。项目资源刷新只加载项目规则与技能摘要。 | [`weyra/main.py`](../weyra/main.py) · [`weyra/service.py`](../weyra/service.py) · [`weyra/coding/resources.py`](../weyra/coding/resources.py) |
| **内容边界与 XML 转义** | 读写两侧执行凭据、持久提示注入及非法 XML 字符筛查；XML 属性与正文分别转义并在序列化后计入条目（4,096 B）与总回忆（60 KiB）字节上限。 | [`weyra/memory.py`](../weyra/memory.py) |
| **显式保存与证据溯源** | `/memory save <name> "<content>"` 写入用户来源并记录摘要审计事件 `memory_write`；模型工具 `memory_save` 新增必填 `evidence`，要求正文为本轮直接用户输入或已送入主模型的成功 `read_file` 原文摘录，拒绝子代理委托文本冒充用户原话；手工改写 Markdown 后旧来源失效。 | [`weyra/coding/memory_capture.py`](../weyra/coding/memory_capture.py) · [`weyra/coding/agent.py`](../weyra/coding/agent.py) · [`weyra/session_commands.py`](../weyra/session_commands.py) |
| **后台周期复盘** | 根 Agent 在 `acceptEdits` / `bypassPermissions` 下默认每 10 个已完成用户轮次异步复盘，使用 `memory` 路由。间隔可配置，`0` 关闭。候选必须有原文证据，名称与现存条目或墓碑冲突、或正文与现存条目重复时跳过。分支切换、清空、取消和关闭会使未提交任务失效。单次 CLI 在输出回答后等待已到期的复盘。`memory_capture` 与 `memory_write` 是旧版读取器可以跳过的审计事件。 | [`weyra/coding/memory_capture.py`](../weyra/coding/memory_capture.py) · [`weyra/main.py`](../weyra/main.py) |
| **跨进程文件锁与崩溃恢复** | 记忆目录共用 `.memory.lock`（POSIX `flock` / Windows `msvcrt.locking`）保护存在性检查、原子替换/删除与 `manifest.json` 刷新；清单保留删除墓碑版本号；写前登记 `pending` 来源并在重启对账时以实际落盘 Markdown 哈希决定是否生效。 | [`weyra/memory.py`](../weyra/memory.py) |

- **当前已知边界**：
  - 普通删除仅影响活跃 Markdown 与后续模型可见记忆，不回写历史事件日志与导出文件；敏感信息历史清理需独立归档保留策略。
  - Windows 跨进程文件锁分支按标准库实现，当前实测环境为 macOS，Windows 跨进程实机行为与真实供应商上的分支摘要质量、后台复盘提取率待后续实测。
  - 压缩前专用采集、跨会话整合、语义冲突合并、FTS5 与向量检索留待后续阶段。

---

### Phase 6 · 技能验证发布与先验识别

- **维护目标与决策历史。** 目标按显式 ID、实际使用快照、名称或别名、BM25 依次决议。用过的快照须与当前路径、版本、正文和资源散列匹配。维护模型只收到少量相关决策摘要，验证用例、产物和详细判词留在验证侧。 [目标决议](../weyra/skills.py) · [在线协调](../weyra/online_skill_evolution.py)
- **验证与发布。** 验证运行固定清单和待发布字节。晋升要求选定指标和成功用例数同时提高，硬断言不能退化。验证缓存绑定模型端点与备用路由。发布记录区分每次尝试，同一项目的跨进程更新会先对账未完成的历史记录。 [验证门禁](../weyra/skill_judge.py) · [发布事务](../weyra/skill_evolution.py)
- **先验识别。** SkillDiff 单独运行时按模型生成草稿并逐份评审，默认只生成可续跑的预览。`--apply` 可验证项目内技能。单技能 DeepSeek 试点跑通了识别和缓存，复核用例两版均通过，因此没有晋升。 [命令与试点](skill-evolution.md#单技能真实试点)

### Phase 7 · 技能级回归与发布复核（2026-12-04 ~ 12-06）

- 项目级清单增加逐题的技能范围、角色和划分。在线维护与 SkillDiff `--apply` 对同一份快照分别冻结 `development` 和 `validation`。失效或被撤销的磁盘清单会阻断自动发布。 [清单与验证](../weyra/skill_judge.py) · [SkillDiff 入口](../weyra/skilldiff_offline.py)
- 既有技能的两臂均加载对应快照。独立验证要求至少一条受影响用例由失败转为通过，并保住此前通过的用例。发布事务重新校验两个窗口、版本和载入哈希，从产物与两轮主观裁判证据复核得分。 [门禁和报告](../weyra/skill_judge.py) · [发布事务](../weyra/skill_evolution.py)
- 回放草稿经过人工登记后进入开发集。会话事件保存回放元数据。审批保留清单原有分组，并拒绝与现有验收断言冲突的重复登记。 [回放与审批](../weyra/skill_replay.py)
- 对 6 个固定本地合成场景配对复核，旧门禁误晋升 3 次，技能级门禁误晋升 0 次。Alibaba `skill-up` 原生规则判题冒烟通过 3 个子用例。SkillLearnBench 完成固定版本与入口预检，公开留出集的真实模型配对结果为 `N/A`。 [评测口径与复现](skill-evolution.md#评测结果)
- 12 月 5 日本地复验覆盖审批撤销与发布互斥、候选溯源、旧草稿复用与审计失败重试、复跑预算和原生验证器判定。新增 5 道公开留出题的配对入口，继续使用固定版本的上游 runner 与验证器。 [回归测试](../tests/test_skill_evolution_closing.py) · [公开评测适配](../benchmarks/skills_eval/public_adapters.py)
- 12 月 6 日补齐无法自动回放的反馈入口。维护者可为原候选补充独立复现输入并审批复跑，来源可追溯。独立验证拒绝与历史开发题精确重复的输入，发布锁内再核对一次。 [回放与审批](skill-evolution.md#会话回放审批复跑与容量治理)

### Phase 8 · 双路径技能演进重构（2026-12-07）

- **改进原因**：`72be2da` 将离线固定数据集上的严格优化门禁（SkillOpt `evaluate_gate()`）直接绑定到每一次运行时反馈修复，导致 5 个实际工程阻塞：空清单 / 零预设验证题无法启动维护与新技能创建；每技能 `2` 开发 / `4` 验证人为题数硬上限；独立验证集饱和后 `no_validation_gain` 停滞；历史业务失败阻断无关修复；`test` 留出集防污染与发布锁内同技能全量回归防跳过复核缺失。
- **核心改动**：
  - **双路径配置与模式绑定**：[config.py](../weyra/config.py) 在 `[skill_evolution]` 新增 `mode`（默认 `"maintenance"`，可选 `"optimization"`）；[online_skill_evolution.py](../weyra/online_skill_evolution.py) 与 [skill_evolution.py](../weyra/skill_evolution.py) 在暂存元数据、审计事件与验证报告中双向绑定 `evolution_mode`，阻断篡改或降级；无 `evolution_mode` 字段的历史草稿在 `resume_draft()` 中默认按严格 `optimization` 恢复，绝不静默降级。
  - **空清单初始化与零预设演进**：[skill_replay.py](../weyra/skill_replay.py) 新增排他写入的 `init-manifest` 子命令；[skill_judge.py](../weyra/skill_judge.py) 与 [skill_evolution.py](../weyra/skill_evolution.py) 在 `maintenance` 模式下允许空验证清单、仅 `protected` 验证清单及零预设 `create` 新技能（保留命名校验、归因校验、禁止优化器新增 `**[FOCUS]**` 与空基线已通过防刷分），空验证窗口分数显式输出 `null`。
  - **移除 `2/4` 题数上限并保留防洪与缓存边界**：移除 `MAX_DEV_CASES_PER_SKILL` / `MAX_VAL_CASES_PER_SKILL`，完整保留待审草稿上限（每技能 10 / 项目 100）、验证缓存上限（64 条 / 2 MiB）、`EXECUTOR_VERSION`、`SCORING_VERSION` 与两个 vendor 目录（`weyra/skillopt_vendor/`、`weyra/skilldiff_vendor/`）零改动。
  - **fail-fast 修复与干净业务级 `known_baseline_failures`**：`maintenance` 模式在 `evaluate()` 中先仅执行 `required_repair_case_ids`（旧版已通过或候选失败时历史回归调用为 0，通过后不重复执行当前题）；禁止给带暂存候选的修复草稿标注 `role="protected"`（`invalid_required_repair_role`）；仅非 `protected`、零硬失败、归因完整、无执行异常且裁判一致的旧/新双失败记入 `known_baseline_failures`，并在 `verify_validation_report()` 独立重算防伪造。
  - **全清单防泄漏、活跃验证重叠治理与发布锁防跳过**：新增 `_test_overlaps()` 与 `_manifest_split_overlaps()` 覆盖 `development`（含已归档）、`validation` 与 `test` 全清单查重；当前轮次去重若命中 `role="protected"` 验证题直接以 `protected_validation_overlap` 暂缓，绝不静默跳过；`approve()` 拒绝与活跃 `validation`（含被本轮排除的 `affected` 题）直接重叠登记，要求先经 `archive-case` 显式解除留出资格以免阻塞后续轮次；`ReplayWindow` 与 `_excluded_by_window` 复用技能/窗口身份绑定，避免跨技能空窗口元数据串用；发布锁内按当前技能重查完整 `validation` 与 `development` 窗口，并发增删改返回 `deferred`（`regression_window_drifted` / `validation_window_drifted`），无关技能变更不互相阻塞。
  - **连续 3 轮离线写作演示**：[demos.py](../weyra/demos.py) 升级为连续 3 轮运行时维护（`1.0.0 → 1.0.1 → 1.0.2 → 1.0.3` 后回滚 `1.0.4`），直接覆盖饱和验证集后继续演进与突破旧 2 题开发上限。
- **验证记录**：新增 19 项 V2 验收测试 [`tests/test_skill_maintenance_v2.py`](../tests/test_skill_maintenance_v2.py)（含跨轮重叠恢复与跨技能空窗口隔离，改前复现失败、改后全部通过）；全量 pytest **194 passed**、Ruff、`benchmarks/reliability/run_suite.py`、`benchmarks/polyglot/report.py`、`scripts/verify_source.py` 与 `python -m build` 全部通过。
- **范围与已知边界**：取消 `2/4` 题上限后，长周期全量回归成本随活跃题数线性增长（当前由 20,000 Token 预算守卫 fail-closed 兜底与维护者手工 `archived: true` 治理，未自创抽样算法）；防泄漏指纹基于精确与路径规范化匹配，不含语义改写去重；真实模型长程泛化尚待外部公开基准（如 SkillLearnBench 配对评测）实测。

### Phase 9 · 技能演化 Textual TUI 可视化审批闭环（2026-12-08）

- **改进原因**：`48ce008` 已具备完整的双路径技能演进与安全门禁后端，但人工审阅、填写验收标准、重建不可回放用例及启动复跑仍需退出 TUI 手动执行三条独立 CLI（`list` / `approve` / `resume`），且普通用户需要理解草稿 ID、JSON 断言与内部工程参数，交互门槛过高。
- **核心改动**（核心演进算法、`weyra/skillopt_vendor/`、`weyra/skilldiff_vendor/`、`weyra/skill_judge.py`、`weyra/skills.py`、`weyra/coding/lifecycle.py`、`weyra/core/` 零改动）：
  - **可选未受信任预填协议与只读审阅接口**：[online_skill_evolution.py](../weyra/online_skill_evolution.py) 在原单次优化器调用中追加可选 `suggested_acceptance` 说明（0 额外模型调用）；[skill_evolution.py](../weyra/skill_evolution.py) 新增 `parse_suggested_acceptance()`（含长度、安全路径、凭据与 ANSI 清洗容错）与只读 `inspect_draft()` / `is_draft_published()` / `latest_draft_outcome()`，核验 `proposals/` 与 `candidates/` 路径和哈希并产出真实红/绿 Diff 与 OCC `review_snapshot`。
  - **共享隔离复跑与原子锁内护栏**：[skill_replay.py](../weyra/skill_replay.py) 提取 CLI 与 Service 共用的 `resume_replay_draft()`（独立 `SessionStore`、独立 `Budget(maintenance_limit=20000)`、独立 `RunContext`，仅 `owns_runtime=True` 时关闭 Runtime）、与 `SkillValidationGate.__init__` 100% 一致的 `check_judge_requirements()`（含归档用例与清单全局 `rubric`）及复用 `freeze_manifest()` / `resolve_plan()` 的 `preview_validation_scope()`；在 `.drafts.lock` 与 `approval_lock` 内分别落地 `expected_status` 与 OCC `expected_snapshot` / 实时基线核验。
  - **Service 并发隔离与严格权限控制**：[service.py](../weyra/service.py) 扩展 `StateSnapshot`（独立维护 `is_evolving`、`skill_validation_running`、`skill_validation_queued`、`pending_skill_count`），分离前台忙闲事件 `_foreground_idle_event` 与全局 `activity`（防排队自我死锁），新增 6 个显式技能审阅方法（`list_skill_drafts`、`get_skill_draft`、`approve_skill_draft`、`reject_skill_draft`、`resume_skill_draft`、`cancel_skill_validation`）。仅 `acceptEdits` / `bypassPermissions` 允许变更操作（`default` / `plan` / `dontAsk` 只读），排队获取串行锁后再次复核权限与会话代数；优雅关闭时先于共享 Runtime 排干全部验证任务。
  - **Textual TUI 可视化闭环与脱敏投影**：[presentation.py](../weyra/presentation.py) 新增 `format_skill_evolution_reason()` 与脱敏的 `summarize_skill_validation_result()`；[state.py](../weyra/tui/state.py) 与 [status_bar.py](../weyra/tui/widgets/status_bar.py) 独立呈现 `🧬 演化`、`⏳ 待验证`、`🧪 验证中` 与 `💡 待审技能: N`；新增非阻塞 [skill_review_card.py](../weyra/tui/widgets/skill_review_card.py)（含可展开新旧技能逐题对照表）与 [skill_review.py](../weyra/tui/modals/skill_review.py)（四选一互斥验收、无独立 `deterministic_only` 开关、预计验证范围、回放重建表单与分阶段按钮）；升级 [skill_viewer.py](../weyra/tui/modals/skill_viewer.py) 支持待学习建议管理；[app.py](../weyra/tui/app.py) 保证与工具 `ApprovalModal` 零耦合，进程重启仅基于持久化审计提示可继续验证而不伪造运行态。
  - **4 场景离线 TUI 演示与 6 张实拍截图**：[demos.py](../weyra/demos.py) 新增 `run_skill_review_tui_demo()`（`learn_success`、`user_reject`、`regression_blocked`、`reconstruct_replay`）与 CLI 入口 `python -m weyra.demos --tui-skill-review all`；新增 [capture_skill_review_screenshots.py](../scripts/capture_skill_review_screenshots.py) 捕获 6 张高清 PNG 截图并更新 [README.md](../README.md) 与 [docs/skill-evolution.md](skill-evolution.md)。
- **验证记录**：新增 30 项零 API 分层回归测试（Service 20 项、Textual Pilot TUI 5 项、端到端 5 项）；全量 pytest **224 passed**、Ruff、`benchmarks/reliability/run_suite.py`、`scripts/verify_source.py` 全部通过；以 `48ce008` 为基准核验两个 vendor 与核心算法/门禁文件零差异。
- **范围与已知边界**：第一版按项目级锁串行执行技能验证且前台对话优先；单次验证沿用 20,000 Token 维护预算上限；验证期间不伪造逐题百分比进度条，完成后展示完整逐题对照证据表。

## 当前基线验收汇总

12 月 8 日完成技能演化 Textual TUI 可视化审批闭环后，全量通过 **224 项 pytest 用例**（较 12 月 7 日 194 项新增 30 项 Service/TUI/E2E 回归）、Ruff、`git diff --check`、源码与 TUI 冒烟（含 3 轮连续离线写作演示与 4 场景 TUI 技能审阅演示）及零 API 可靠性基准。两个上游 vendor 目录与核心演进门禁算法零改动，并完整保留既有 `python -m weyra.skill_replay` CLI。TUI 回归需要安装 `[tui]`。

- 分支摘要、凭据筛查和终端取消回归（7 项）：[`tests/test_branch_summary.py`](../tests/test_branch_summary.py)
- 记忆存储、并发锁与安全边界回归（24 项）：[`tests/test_memory_store.py`](../tests/test_memory_store.py)
- 记忆上下文投影、脱敏、开关与压缩兼容回归（11 项）：[`tests/test_memory_context.py`](../tests/test_memory_context.py)
- 记忆证据溯源、后台周期复盘与旧版读取回归（8 项）：[`tests/test_memory_capture.py`](../tests/test_memory_capture.py)
- 技能发现、演进护栏、验证缓存、回滚归档及 SkillDiff 回归（52 项）：[`tests/test_skill_evolution_2026.py`](../tests/test_skill_evolution_2026.py)
- 技能级选题、双窗口发布证据、回放审核、验证清单访问隔离和基准适配（36 项）：[`tests/test_skill_scoped_regression.py`](../tests/test_skill_scoped_regression.py)
- 回放与人工重建、发布并发、预算及公开评测配对（33 项）：[`tests/test_skill_evolution_closing.py`](../tests/test_skill_evolution_closing.py)
- 双路径演进（`maintenance` / `optimization`）、空清单与新技能创建、fail-fast 修复、全清单 `test`/活跃 `validation` 防泄漏、跨技能空窗口隔离及历史草稿兼容回归（19 项）：[`tests/test_skill_maintenance_v2.py`](../tests/test_skill_maintenance_v2.py)
- 技能审阅应用服务层权限、排队无死锁、OCC、全清单裁判预检、资源隔离与进程重启恢复回归（20 项）：[`tests/test_skill_review_service.py`](../tests/test_skill_review_service.py)
- 技能审阅 Textual Pilot TUI 交互、回放重建表单、安全转义与工具审批共存回归（5 项）：[`tests/test_skill_review_tui.py`](../tests/test_skill_review_tui.py)
- 技能审阅 4 场景离线 TUI 演示、连续 3 轮演进与重启恢复端到端回归（5 项）：[`tests/test_skill_review_e2e.py`](../tests/test_skill_review_e2e.py)
- 只读轨迹审计回归（3 项）：[`tests/test_trace_audit.py`](../tests/test_trace_audit.py)
- 零 API 故障注入（6/6）与 30 轮演进套件集成回归（1 项）：[`tests/test_reliability_benchmarks.py`](../tests/test_reliability_benchmarks.py)

复现命令：

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
.venv/bin/python benchmarks/reliability/run_suite.py --out /tmp/weyra-reliability.json
.venv/bin/python benchmarks/polyglot/report.py
.venv/bin/python scripts/verify_source.py
.venv/bin/python -m build
```

---

## 后续演进更新规范

后续合入主分支的功能迭代、架构重构或评测更新，均直接按以下结构追加至本文档并同步更新顶部“演进总览”表，避免散落单次专题草稿：

```markdown
### Phase N · <阶段主题>（YYYY-MM-DD）

- **关键提交 / PR**：`<commit>` / `#<pr>`
- **改进原因**：<复现问题或演进动机>
- **核心改动**：<按模块列出设计决策、新增事件/命令/配置与源码链接>
- **验证记录**：<测试命令、通过项数与关键指标>
- **范围与已知边界**：<明确未覆盖场景与后续计划>
```
