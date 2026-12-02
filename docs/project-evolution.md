# Weyra 项目演进与更新报告

**维护基线**：`0.1.4` · **最新更新**：2026-12-02 · **定位**：面向持续演进的公开里程碑与架构变更记录

> 本文档按时间线汇总 Weyra 自立项以来的核心架构演进、关键修复与验证口径，供后续版本更新持续追加。技能演进机制与 Aider Polyglot 逐语言评测细则见专篇 [技能演进技术报告与评测](skill-evolution.md)。

---

## 演进总览

| 阶段 | 时间 | 关键提交 / PR | 核心演进内容 |
| --- | --- | --- | --- |
| **Phase 1 · 核心运行时成型** | 2026-10-16 ~ 10-28 | `8a8f14e` → `2b6357a` → `69ca779` | 建立 ReAct 主循环、SQLite Session Tree DAG、双队列、结构化压缩、两阶段预算及有界技能重放校验 |
| **Phase 2 · 执行边界与应用发布** | 2026-11-03 ~ 11-16 | `3161933` → `f649c8b` | 收敛 `PreparedStep` 与不可变工具快照、六个独立领域投影与 SQLite v2、`GoalRef` CAS、多文件 Patch 与 Textual TUI 发布 |
| **Phase 3 · 五语言编码评测冻结** | 2026-11-21 ~ 11-25 | PR `#1`–`#5` (`fe4e586` · `ed136fa` · `2d28829`) | 冻结 Aider Polyglot 五语言 168 有效配对评测（72.62% vs 65.48%，修复率 60.98% vs 50.41%，Token −13.66%）与离线复算脚本 |
| **Phase 4 · 技能演进重构与只读审计** | 2026-11-26 ~ 11-29 | `d5f5c86` → `6cada82` → `139621c` | 引入固定版本 SkillOpt / SkillDiff 移植模块，收敛自研技能核心（−30.0%），落地 `**[FOCUS]**` 护栏、`/<skill-name>` 显式调用、验证错误隔离与 SQLite 只读轨迹审计 |
| **Phase 5 · 分支摘要与记忆系统修复** | 2026-12-02 | `3a85c5b`（合并至 `main`） | 新增 `/branch` 离开路径摘要与恢复卡片；系统性修复 `MemoryStore`、上下文投影过滤、安全筛查、证据溯源、后台异步复盘与跨进程文件锁 |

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
  - 在 GLM-5.3-Flash、最多两次提交、无网络 Docker 判题协议下，168 组最终有效配对上 Weyra 两轮通过 **122/168（72.62%）vs 基线 110/168（65.48%）**（相对提升 +10.91%，净胜 +12 题）；首轮失败自修复率 **60.98% vs 50.41%**（相对提升 +20.95%）；实际 Token 消耗降低 **13.66%**。
  - 公开冻结协议 [`benchmarks/polyglot/protocol.json`](../benchmarks/polyglot/protocol.json)、提示策略 [`benchmarks/polyglot/policy.py`](../benchmarks/polyglot/policy.py)、逐题判定 [`benchmarks/polyglot/results.csv`](../benchmarks/polyglot/results.csv) 与离线复算脚本 [`benchmarks/polyglot/report.py`](../benchmarks/polyglot/report.py)。

### Phase 4 · SkillOpt / SkillDiff 演进重构与只读审计（2026-11-26 ~ 11-29）

- **关键提交**：`d5f5c86`、`6cada82`、`50f11f0`、`93da012`、`139621c`
- **核心进展**：
  - 引入固定版本开源移植实现 [`weyra/skillopt_vendor/`](../weyra/skillopt_vendor)（Microsoft SkillOpt）与 [`weyra/skilldiff_vendor/`](../weyra/skilldiff_vendor)（SkillDiff），将自研技能核心从 3,386 行收敛至 2,369 行（−30.0%）。
  - 统一标准技能目录发现优先级、`<available_skills>` 摘要披露、`skill` 工具按需加载与任务正文/行首 `/<skill-name>` 显式调用（`139621c` 补齐行首显式调用路由与单用例验证异常隔离，防止部分失败中断其余缓存复用）。
  - 新增零 API 可靠性基准 [`benchmarks/reliability/run_suite.py`](../benchmarks/reliability/run_suite.py)（6/6 故障注入、30 轮连续演进保留 4/4 `**[FOCUS]**` 专家条款、0 次裁判调用、46/96 缓存命中）与 SQLite `?mode=ro` 只读轨迹审计 [`weyra/trace_audit.py`](../weyra/trace_audit.py)。
  - 详见专篇 [技能演进技术报告与评测](skill-evolution.md)。

---

### Phase 5 · 分支摘要与记忆系统修复（2026-12-02）

- **关键提交**：`3a85c5b`（合并至 `main`）

本阶段围绕长会话分支探索与项目级记忆的正确性、安全边界与并发一致性完成了两项核心升级，并合并至 `main`。

#### 5.1 `/branch` 离开路径摘要

- **改进原因**：此前 `SessionStore.branch()` 仅切换活动叶节点并记录 `branch` 审计事件；在分支 A 查明的失败原因与约束回到较早分支 B 后，模型沿 B 父链恢复上下文时会丢失 A 上的探索结论。
- **实现机制**：
  1. **共同祖先裁剪取材**：`/branch [record]` 校验目标记录存在且不处于未闭合工具批次，沿当前叶节点回溯至与目标分支的最近共同祖先或 `/clear` 边界，仅抽取用户指令与助手正文，同时过滤记忆负载。 [`weyra/session.py`](../weyra/session.py) · [`weyra/session_commands.py`](../weyra/session_commands.py)
  2. **预算受控的压缩路由摘要**：[`weyra/core/branch_summary.py`](../weyra/core/branch_summary.py) 通过 `compression` 路由生成最多 4 条要点摘要（输入上限 4,096 Token、输出上限 384 Token、不声明工具），计入会话调用与 Token 预算。
  3. **事务落盘与双视图恢复**：同一 SQLite 事务写入 `branch` 与 `branch_summary` 事件（`ignorable=True`）；`messages` 投影单元版本升至 `state_version=2`，将摘要作为 `source="branch_summary"` 事实消息注入后续主模型上下文，展示层恢复为「分支摘要」卡片。 [`weyra/event_schema.py`](../weyra/event_schema.py) · [`weyra/projections.py`](../weyra/projections.py) · [`weyra/presentation.py`](../weyra/presentation.py) · [`weyra/tui/app.py`](../weyra/tui/app.py)
  4. **跳过、降级与取消**：`/branch <record> --no-summary` 或无新增正文时跳过模型调用；模型失败、预算不足或输出无效时提示摘要不可用并继续切换；用户取消时保留原活动分支且不写入事件；切换期间通过 `_branching` 阻止并发输入和队列写入。 [`weyra/coding/agent.py`](../weyra/coding/agent.py) · [`weyra/service.py`](../weyra/service.py)

#### 5.2 记忆系统修复与证据溯源闭环

- **修复前的问题**：记忆库按文件名前 200 条截取交给辅助模型导致高分条目漏召回；辅助模型超时丢失本地匹配、维护预算耗尽阻断主轮次；同轮修改/删除记忆后旧注入与搜索结果仍滞留模型视图；关闭记忆后入口与资源加载仍暴露记忆；同名并发写存在版本与正文串扰；模型 `memory_save` 可写入任意无证据内容并回显正文；缺少自动化后台记忆产出路径。
- **核心改动**：

| 维度 | 实现要点 | 对应源码 |
| --- | --- | --- |
| **增量 BM25 候选与安全降级** | 单次目录快照按文件状态增量读取、按内容哈希复用分词，取 BM25 正分前 200 条交辅助模型（5 条上限、8 秒超时）；无正分跳过模型，超时/错误/预算不足降级回本地排名，合法 `[]` 放弃注入，结束后重验版本与哈希，召回原因写入 `memory_recall`。 | [`weyra/memory.py`](../weyra/memory.py) · [`weyra/frontmatter.py`](../weyra/frontmatter.py) · [`weyra/coding/lifecycle.py`](../weyra/coding/lifecycle.py) |
| **模型视图实时过滤** | 会话桥接层按项目路径、名称、版本和哈希重查可见性：失效自动注入从模型视图移除，失效 `memory_search` 保留工具配对并提示重搜，历史 `memory_save` / `memory_delete` 仅保留脱敏回执或状态并省略历史调用参数；压缩、分支摘要与容量测算共用过滤视图，且保留已修剪结果。 | [`weyra/coding/session_bridge.py`](../weyra/coding/session_bridge.py) · [`weyra/core/context.py`](../weyra/core/context.py) |
| **全局开关与按需加载** | 新增 `--no-memory` 与 `--memory-nudge-interval`；关闭后不创建记忆目录、不暴露记忆工具、禁用 `/memory save` 并过滤历史会话记忆；资源刷新不再拼接记忆清单。 | [`weyra/main.py`](../weyra/main.py) · [`weyra/service.py`](../weyra/service.py) · [`weyra/coding/resources.py`](../weyra/coding/resources.py) |
| **内容边界与 XML 转义** | 读写两侧执行凭据、持久提示注入及非法 XML 字符筛查；XML 属性与正文分别转义并在序列化后计入条目（4,096 B）与总回忆（60 KiB）字节上限。 | [`weyra/memory.py`](../weyra/memory.py) |
| **显式保存与证据溯源** | `/memory save <name> "<content>"` 写入用户来源并记录摘要审计事件 `memory_write`；模型工具 `memory_save` 新增必填 `evidence`，要求正文为本轮直接用户输入或已送入主模型的成功 `read_file` 原文摘录，拒绝子代理委托文本冒充用户原话；手工改写 Markdown 后旧来源失效。 | [`weyra/coding/memory_capture.py`](../weyra/coding/memory_capture.py) · [`weyra/coding/agent.py`](../weyra/coding/agent.py) · [`weyra/session_commands.py`](../weyra/session_commands.py) |
| **后台周期复盘** | 根 Agent 在免交互写模式（`acceptEdits` / `bypassPermissions`）下每满 10 个已完成用户轮次（可配置，0 关闭）异步复盘，仅新增带原文证据且不与既有名称/正文/删除墓碑冲突的候选，审计写入 `memory_capture`；分支切换、清空、取消、关闭时失效未提交任务，单次 CLI 在输出回答后等待到期复盘。 | [`weyra/coding/memory_capture.py`](../weyra/coding/memory_capture.py) · [`weyra/main.py`](../weyra/main.py) |
| **跨进程文件锁与崩溃恢复** | 记忆目录共用 `.memory.lock`（POSIX `flock` / Windows `msvcrt.locking`）保护存在性检查、原子替换/删除与 `manifest.json` 刷新；清单保留删除墓碑版本号；写前登记 `pending` 来源并在重启对账时以实际落盘 Markdown 哈希决定是否生效。 | [`weyra/memory.py`](../weyra/memory.py) |

- **当前已知边界**：
  - 普通删除仅影响活跃 Markdown 与后续模型可见记忆，不回写历史事件日志与导出文件；敏感信息历史清理需独立归档保留策略。
  - Windows 跨进程文件锁分支按标准库实现，当前实测环境为 macOS，Windows 跨进程实机行为与真实供应商上的分支摘要质量、后台复盘提取率待后续实测。
  - 压缩前专用采集、跨会话整合、语义冲突合并、FTS5 与向量检索留待后续阶段。

---

## 当前基线验收汇总

当前公开回归套件覆盖 **7 个零 API 测试文件、58 项用例**：

- 分支摘要回归（4 项）：[`tests/test_branch_summary.py`](../tests/test_branch_summary.py)
- 记忆存储、并发锁与安全边界回归（24 项）：[`tests/test_memory_store.py`](../tests/test_memory_store.py)
- 记忆上下文投影、开关与压缩兼容回归（10 项）：[`tests/test_memory_context.py`](../tests/test_memory_context.py)
- 记忆证据溯源与后台周期复盘回归（7 项）：[`tests/test_memory_capture.py`](../tests/test_memory_capture.py)
- 技能发现、演进护栏与验证缓存回归（9 项）：[`tests/test_skill_evolution_2026.py`](../tests/test_skill_evolution_2026.py)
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
