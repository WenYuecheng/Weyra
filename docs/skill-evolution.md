# Weyra 技能演进技术报告与评测

**重构对照快照** [`50f11f0`](https://github.com/WenYuecheng/Weyra/commit/50f11f06c19c1117d9cb7db56a95b253f19d943a) · **运行机制更新** 2026-12-08

分支摘要、项目记忆与当前工程回归见[项目演进与更新报告](project-evolution.md)。

## 摘要

Weyra 在后台从用户反馈生成有界的技能补丁，并按 `maintenance`（运行时故障驱动维护，默认）与 `optimization`（独立验证集严格优化）两条路径执行校验与发布。审核后的自动回放或人工重建作为当前修复与历史回归用例，发布锁内会再次核对模式绑定、完整用例窗口、产物、技能归因和安全检查。6 个零 API 合成场景中，误晋升从 3 次降至 0 次，两组各保留 1 次有效晋升。本文也记录 19 项双路径 V2 专项回归、30 轮维护压力测试及 168 道五语言编码系统级配对评测。

## 技术演进

| 阶段 | 设计演进 | 可核查来源 |
| --- | --- | --- |
| 10 月下旬 · 技能从可加载走向可维护 | 技能快照与资源指纹、局部 `replace` / `append`、知识备注及版本发布成形。随后加入用户原任务快照、有界重放和验证缓存，支持将当前修正放回原任务检验。 | [核心发布 `2b6357a`](https://github.com/WenYuecheng/Weyra/commit/2b6357a) · [重放 `69ca779`](https://github.com/WenYuecheng/Weyra/commit/69ca779) |
| 11 月上中旬 · 运行时具备可靠的执行边界 | 模型步骤和工具准入收敛到统一路径，领域投影、目标恢复和审批后的策略重检为长任务与技能维护提供宿主能力。 | [后端收敛 `3161933`](https://github.com/WenYuecheng/Weyra/commit/3161933) · [应用发布 `f649c8b`](https://github.com/WenYuecheng/Weyra/commit/f649c8b) |
| 11 月 24–25 日 · 冻结编码评测 | 公开五语言逐题判定、固定协议和离线复算，建立任务级对照与失败后修复的评估口径。 | [PR #5](https://github.com/WenYuecheng/Weyra/pull/5) · [重构前快照 `2d28829`](https://github.com/WenYuecheng/Weyra/commit/2d288297381cdf3e7330651e79e26020799a37fc) |
| 11 月 26 日 · 增加演进护栏 | 在原有重放之上引入专家锚点、被拒编辑记录、无技能创建对照和 SQLite 只读轨迹审计，加入故障注入与 30 轮离线测试。 | [过渡版 `d5f5c86`](https://github.com/WenYuecheng/Weyra/commit/d5f5c865334ef99b4040476a142d62fa4cdd5847) |
| 11 月 27 日 · 统一调用与演进实现 | 引入 SkillOpt 和 SkillDiff 的固定版本实现，统一模型加载、用户显式调用、结构化编辑、验证评分与发布记录。 | [重构 `6cada82`](https://github.com/WenYuecheng/Weyra/commit/6cada822fb48d6c1e1fd0f93266c7f77ba087019) · [配置同步 `50f11f0`](https://github.com/WenYuecheng/Weyra/commit/50f11f06c19c1117d9cb7db56a95b253f19d943a) |
| 11 月 29 日 · 修正交互调用与验证缓存 | CLI 与 TUI 将行首技能调用提交为用户任务。单用例执行异常会暂停晋升，后续验证仍可复用其他已完成用例的结果。 | [修正 `139621c`](https://github.com/WenYuecheng/Weyra/commit/139621c33b2de63f3776c60481fbf75283c21b84) |
| 12 月 3 日 · 绑定验证与待发布版本 | 维护固定目标身份和编辑预算，验证与发布共用候选文件字节，增加决策历史与可单独运行的 SkillDiff 先验识别。 | [项目演进第 6 阶段](project-evolution.md#phase-6--技能验证发布与先验识别) |
| 12 月 4 日 · 技能级回归验证、回放绑定与容量治理 | 升级为按 `skill_id`/`role`/`split` 精确选题与冻结窗口、分离归因/业务正确性/安全断言、支持具名布尔主观合规裁判与发布锁内统一复核；前台反馈改为仅暂存候选与待审草稿，经 `python -m weyra.skill_replay` 审批后手动复跑并核验本轮实际修复；关闭程序化旧式回调与无窗口发布入口；补齐每技能 2 开发 / 4 验证 / 10 草稿（项目 100 草稿）容量上限与 SkillLearnBench 遥测/故障分类。 | [验证门禁](../weyra/skill_judge.py) · [回放与 CLI](../weyra/skill_replay.py) · [离线公开适配](../benchmarks/skills_eval/public_adapters.py) |
| 12 月 6 日 · 人工重建反馈用例 | 采集不完整时保留带来源的脱敏草稿。维护者补充固定输入和断言，再复跑原候选。验证窗口检查同技能的历史开发输入，发布锁内再次复核。 | [交互回放与审批](#会话回放审批复跑与容量治理) · [上游源码归属](../THIRD_PARTY_NOTICES.md#alibaba-skill-up-observer-source-and-evaluation-interfaces) |
| 12 月 7 日 · 双路径演进（运行时维护与优化分流） | 参考 SkillHone 双路径分工与 Alibaba `skill-up` 回归维护语义，将技能演进分为 `maintenance`（运行时故障驱动，默认）与 `optimization`（固定独立验证集严格增益，复用 SkillOpt `evaluate_gate()`）。支持 `init-manifest` 初始化空清单、零预设验证题维护与新技能创建；移除 2 开发 / 4 验证人为题数上限（保留 10 / 100 待审草稿防洪）；在 `maintenance` 中先跑当前修复题实现 fail-fast，支持干净业务级 `known_baseline_failures` 显式上报、全清单 `test` 防污染与发布锁内同技能全量回归防跳过复核。 | [双路径架构](#有界编辑专家条款与双路径发布) · [配置模板](../weyra.example.toml) · [V2 验收矩阵](../tests/test_skill_maintenance_v2.py) |
| 12 月 8 日 · Textual TUI 可视化审批闭环 | 在不改动 SkillOpt / SkillDiff / `SkillValidationGate` 核心门禁算法的前提下，在单次优化器调用中扩展可选未受信任 `suggested_acceptance` 预填协议，在 `WeyraAppService` 新增独立资源隔离的验证调度、OCC 快照校验、严格权限一致性（仅 `acceptEdits` / `bypassPermissions`）与 6 个显式技能审阅接口，并在 Textual TUI 提供非阻塞学习建议卡片、`SkillReviewModal`（真实 Diff、预计验证范围、四选一互斥验收、回放重建表单）、可展开新旧技能逐题证据表与 `/skills` 待学习建议管理面板，同时完整保留既有 `weyra.skill_replay` CLI。 | [TUI 可视化审批闭环](#tui-可视化审批闭环) · [离线 TUI 演示](../weyra/demos.py) · [TUI 交互与端到端测试](../tests/test_skill_review_tui.py) |

### 新旧机制对照

| 维度 | 重构前 `2d28829` | 过渡版 `d5f5c86` | 新版 `50f11f0` |
| --- | --- | --- | --- |
| 技能发现与调用 | 默认项目与用户根目录，词法召回与工具加载 | 扩展技能元数据、证据和过程审计 | 项目共享根、调用方分流、`<available_skills>`、`/<skill-name>` 和同一正文渲染 |
| 维护目标 | 显式 ID、使用记录、名称或别名匹配、词法回退 | 继承级联定位并扩充轨迹证据 | 协调器优先用显式 ID 或上一轮唯一激活记录，多个激活项时弃权。BM25 用于目录召回，无预选目标时由提议处理分支决定后续动作 |
| 编辑与负反馈 | 自定义两种操作及固定条数、字符限制，独立知识备注 | 自定义补丁加 `[ANCHOR]`、边界知识保护和被拒缓冲 | SkillOpt 四种原语、可配操作数调度、逐条应用报告、被拒编辑回流。SkillOpt-Sleep 的 `LEARNED` 写入另有存储接口 |
| 专家知识保护 | 精确匹配编辑目标，业务规则由回归用例覆盖 | 手工专家锚点与边界知识 | SkillDiff 切分 Markdown 项，对给定先验样本做词法覆盖标注，维护入口检查受保护条款文本 |
| 验证对象 | 当前反馈任务的有界重放，加独立样本与缓存 | 保留重放，引入确定性短路和无技能创建对照 | 固定清单隔离执行，复用基于内容寻址的结果。候选评分须超过当前分数，并保持单题执行硬检查 |
| 发布与可观测性 | 内容哈希、版本归档、乐观并发检查及恢复 | 增加故障注入、过程统计与技能采用记录 | 提案、验证和发布关联到事件 ID，保留原子替换、版本归档、恢复与显式回滚，SQLite 审计可独立运行 |

以历史快照 `2d28829` 和 `50f11f0` 的 `skills.py`、`online_skill_evolution.py`、`skill_evolution.py`、`skill_judge.py` 和旧重放模块为统计范围，重构当时的自研技能核心从 **3,386 行收敛为 2,369 行（−30.0%）**。计入 **1,041 行**固定来源的 SkillOpt / SkillDiff 移植代码后为 **3,410 行**。统计含注释与空行，以 `git show <revision>:<file> | wc -l` 计数。它说明自研职责从重复实现收敛到协议和发布编排。

## 运行机制

图 1 展示技能使用以及会话反馈后的默认维护流程（`maintenance` 路径）。候选字节在后台暂存，反馈用例经人工审批后进入当前修复（fail-fast）与全量历史回归校验；若配置为 `optimization` 路径，则要求非空独立验证集并由 SkillOpt `evaluate_gate()` 严格提升分数。

```mermaid
flowchart TD
    catalog["发现 SKILL.md<br/>保存技能快照"]
    catalog --> model["模型读取目录摘要<br/>按需调用 skill 工具"]
    catalog --> user["任务内指定 /技能名<br/>注入技能正文"]
    model --> run["任务执行与 SQLite 事件"]
    user --> run
    run --> audit["只读轨迹审计"]
    run --> evidence["后续输入触发维护<br/>加入交互与执行证据"]
    evidence --> scope["锁定目标技能与清单窗口<br/>（maintenance 允许空验证集）"]
    scope --> edit["SkillOpt 生成补丁<br/>检查 FOCUS 条款"]
    edit --> draft["暂存候选与待审草稿"]
    draft -->|采集完整| review["人工核对输入与验收标准"]
    draft -->|采集不完整| rebuild["人工重建独立任务与固定输入"]
    rebuild --> review
    review -->|批准后复跑原候选| check["maintenance：先跑当前修复题（fail-fast）<br/>再跑全量历史回归与零退化校验"]
    check -->|当前修复转通过且零退化| publish["发布新版本（锁内复核全量范围）<br/>保存快照供回滚"]
    check -->|退化或未修复| feedback["记录拒绝原因<br/>回流后续维护"]
    publish --> catalog
    classDef entry fill:#e8eefb,stroke:#48659a,color:#102441
    classDef gate fill:#0c4374,stroke:#0c4374,color:#fff
    classDef verified fill:#dff3ef,stroke:#317d70,color:#103d36
    classDef data fill:#edf3f7,stroke:#6e8298,color:#102441
    class catalog,model,user entry
    class check gate
    class publish,feedback verified
    class run,audit,evidence,scope,edit,draft,rebuild,review data
```

**图 1.** *技能披露、后台维护及版本发布。* 实线表示运行时中的信息流和条件分支。

### 发现、披露与调用

默认按 `.weyra/skills` → `.agents/skills` → `~/.weyra/skills` → `~/.agents/skills` → 项目旧目录 `skills` 解析优先级。传入 `skill_dirs` 时，该列表占用用户目录的位置。扫描支持类别子目录，并在同一根目录内报告重名。正文以 `SKILL.md` 和受支持的 frontmatter 字段组织。Weyra 采用 Agent Skills 的目录格式与渐进披露惯例，并参考 DeepSeek Harness 的调用协议以及 Pi、Hermes 的目录和资源设计。 [发现源码](../weyra/skills.py) · [Agent Skills 规范](https://agentskills.io/specification) · [DeepSeek Harness 技能工具](https://github.com/deepseek-ai/deepseek-harness/tree/ce7073d51254c26cd63b22a60835b8f948deb447/packages/skill/tool-skill) · [Pi 技能](https://github.com/earendil-works/pi/blob/4270522473e677ddba7b093caa0064a3df51d459/packages/coding-agent/docs/skills.md) · [Hermes 技能工具](https://github.com/NousResearch/hermes-agent/blob/590af66a58c2b3eb3c5edd1dcfefa09c625ae18a/tools/skills_tool.py)

工作区资源刷新通过带版本的消息发布完整可见摘要。常规轮次的技能准备另有任务候选提示，模型可见技能超过 8 个时用 BM25 取至多 5 个匹配项。模型发起 `skill(name)` 后加载正文，资源可经 `skill(name, file_path=…)` 或已加载快照上的 `skill_resource` 读取，读取时校验目录、符号链接与 SHA-256 指纹。运行时在任务正文中识别空白边界内的 `/<skill-name>` 并注入技能正文。交互式 CLI 与 TUI 支持行首技能调用，内置命令优先。运行中的会话将行首技能任务排进后续轮次，届时按任务加载技能。`disable-model-invocation` 与 `user-invocable` 控制各自的调用入口。 [命令与技能分流](../weyra/session_commands.py) · [资源刷新](../weyra/coding/resources.py) · [轮次准备](../weyra/coding/lifecycle.py) · [工具注册](../weyra/coding/agent.py)

### 有界编辑、专家条款与双路径发布

当演进启用且会话具备编辑权限，后续输入与上一轮交互形成反馈窗口。维护目标按显式 ID、实际使用快照、名称或别名、BM25 依次决议。系统核对已使用版本及资源散列，强证据失效或多候选时弃权。正常运行中的 Agent 根据技能摘要与任务选择 `skill` 工具。维护模型收到宿主锁定的目标和编辑预算，使用现有 SkillOpt 补丁原语，超出条数或每条 `target` 加 `content` 的字节限额会在沙箱验证前被拒绝。默认单条上限 4 KiB，可用 `[skill_evolution].max_edit_bytes` 调整。 [运行时披露](../weyra/coding/lifecycle.py) · [后台协调](../weyra/online_skill_evolution.py) · [SkillOpt](https://doi.org/10.48550/arXiv.2605.23904)

已标记的专家条款按精确技能路径记录在发布审计中。列表内联标记和段落、代码块、表格前的独立标记都会被识别。候选与回滚同时保留条款内容和标记。决策历史复用现有证据、提议、验证和终态文件，按问题相关度至多回流 4 条、合计 2 KiB，包括已经落盘的成功修改与可修正的失败经验。优化器在原来的单次请求中收到修改摘要和汇总指标，留出题目、产物和详细判词保存在验证侧。 [存储与保护](../weyra/skill_evolution.py) · [SkillHone 第 2.3 节](https://arxiv.org/html/2606.08671v4#S2.SS3)

验证在独立临时工作区运行，并按 `[skill_evolution].mode` 区分两条路径，发布报告与暂存元数据双向绑定 `evolution_mode`，防止把 `maintenance` 报告冒充为 `optimization` 晋升（无 `evolution_mode` 字段的历史草稿在 `resume_draft()` 中默认按严格 `optimization` 恢复，绝不静默降级）：

- **`maintenance`（运行时故障驱动维护，会话反馈默认）**：对齐 SkillHone 故障驱动维护与 Alibaba `skill-up` 回归语义。允许空清单或仅含 `protected` 验证题的清单，也支持零预设创建新技能（仍保留名称校验、归因检查、禁止优化器新增 `**[FOCUS]**` 与空基线已通过防刷分）。`resume_draft()` 先仅执行当前修复题（`required_repair_case_ids`，禁止标注为 `protected`）：若旧版已通过或候选未通过，立即中止且历史回归调用为 0；修复通过后再执行剩余历史开发题与现有独立验证题（绝不重复执行当前修复题），要求历史已通过用例与所有 `protected` 用例零退化、硬安全失败为 0、归因完整。其他非 `protected` 历史开发题若出现干净的业务级持续失败（零硬失败、归因完整、无执行异常且裁判一致），记入 `known_baseline_failures` 而不阻断无关修复。空独立验证窗口下 `old.score` / `candidate.score` / `best_score` 均为 `null`，不虚构满分或零分。
- **`optimization`（独立数据集驱动优化）**：完整保留原有 Microsoft SkillOpt 严格优化门禁。要求非空独立 `validation` 窗口且至少包含 1 道 `affected` 用例，经 `weyra.skillopt_vendor.gate.evaluate_gate()` 严格分数与通过数双提升方可发布，并在原子发布后推进历史最优分。离线 `validate_annotation()` 同样沿用 `optimization` 门禁。

既有技能的两臂使用同一 `skill_invocation` 路径加载各自快照。报告分别记录技能归因、业务正确性与安全检查。确定性用例使用直接产物断言，裁判请求为 0。主观用例用两次换序比较获得每臂的必需布尔判定，`hard` 依据一致的合规结论，`soft` 与 `mixed` 还要求偏好一致。全清单隔离规则覆盖 `development`（含已归档）与 `validation`、`development`（含已归档）与 `test`、`validation` 与 `test` 的精确/路径规范化查重；当前轮次去重若命中 `role="protected"` 的验证题，直接以 `protected_validation_overlap` 暂缓，绝不静默跳过保护题。 [验证器与缓存](../weyra/skill_judge.py) · [换序评审研究](https://doi.org/10.48550/arXiv.2306.05685)

发布前与发布锁内共用 `verify_validation_report()`，核验模式绑定、两组窗口哈希、执行和评分版本、技能加载哈希、逐题顺序及独立重算的 `known_baseline_failures`。`Agent`、`EvolutionStore.maintain()`、`validate_annotation()` 及最终发布事务只接受内置技能级 `SkillValidationGate` 及其冻结 `ReplayWindow`，程序化任意回调或无窗口报告在前置检查即被拦截。发布锁内还会按当前技能重查清单实时状态：验证期间若同技能新增、修改或归档了回归用例，返回 `deferred`（`regression_window_drifted` / `validation_window_drifted`）要求重跑，而不受其他无关技能清单变更干扰；撤销清单或窗口（包含空窗口）则阻断发布。 [发布事务与恢复](../weyra/skill_evolution.py)

### 会话回放、审批复跑与容量治理

`ReplayCapture` 在文件锁内捕获首次访问的文件前像。单文件上限 64 KiB，总量上限 128 KiB，最多 8 个文件，草稿任务文本上限 8,000 字符。依赖前文、项目指令、记忆、自定义系统指令或不受支持工具的任务由维护者重建测试输入。通用会话事件与维护审计保存摘要元数据，旧会话在导出时会过滤回放原文。 [回放采集与导出](../weyra/skill_replay.py) · [会话导出](../weyra/session.py)

前台会话后续输入由宿主标记为 `session_followup`。后台维护固定采用单一路径：`maintain()`（0 验证调用，暂存候选与待审草稿）→ `approve`（0 模型调用，核对输入并登记回归题）→ `resume_draft()`（0 优化器调用，fail-fast 校验并发布）→ `_commit()`（原子提交与锁内复核）。采集完整时草稿带有固定输入；采集失败时保留原因和交互来源，等待维护者提供独立的复现任务；普通后续输入（如“谢谢”）被模型判定为 `discard` 时不生成待审草稿。 [Observer 源码归属](../THIRD_PARTY_NOTICES.md#alibaba-skill-up-observer-source-and-evaluation-interfaces)

维护者通过宿主命令 `python -m weyra.skill_replay` 完成人工闭环。`init-manifest` 在项目目录内排他初始化空清单 `{"scoped": true, "cases": []}`；`approve` 补充可信断言，把用例登记为 `development`（带暂存候选的修复草稿不可标记为 `protected`，且禁止与活跃 `validation` 或 `test` 题重叠——若与活跃 `affected` 验证题重叠，须先显式执行 `archive-case` 解除其留出资格，避免后续轮次触发 `validation_development_overlap` 阻塞），模型调用为 0；`resume` 核对暂存事件、模式、原提议、候选字节、回放身份、批准的用例哈希、基线和冻结窗口，优化器调用为 0。复跑与验证共享 20,000 Token 预算。已写入清单但尚未完成草稿落盘时返回 `approval_not_finalized`，可用原审批参数重试。 [回放与 CLI](../weyra/skill_replay.py) · [发布事务](../weyra/skill_evolution.py)

活跃开发题与独立验证题不再设置 `2 / 4` 人为上限，所有活跃用例完整纳入回归与验证；待审草稿继续保留每技能 **10 条**、项目合计 **100 条** 的防洪上限。归档过时条目（`archived: true`）用于退出活跃回归，但归档开发题仍持续参与 `validation` 与 `test` 的防泄漏查重。验证缓存沿用既有上限（每技能 64 条 / 2 MiB）。文件工具拒绝访问技能演进私有路径、验证缓存和验证清单，覆盖配置文件和 Python SDK 两种清单传入方式，并把保护路径传递给子代理。前台 Shell 继承宿主用户权限，独立验证工作区仅保留受限文件与技能工具。 [审批与 CLI](../weyra/skill_replay.py) · [文件工具校验](../weyra/core/tools.py) · [Shell 执行](../weyra/tools.py)

遇到 `validation_development_overlap:<验证题 ID>/<开发题 ID>`、`test_development_overlap:<测试题 ID>/<开发题 ID>` 或 `test_validation_overlap:<测试题 ID>/<验证题 ID>` 时，可根据题号定位冲突并替换重复样本。判重比较去除首尾空白的任务文本与规范化路径下的输入文件内容，仅改变题号或文件路径写法仍会命中。 [选题与防重叠复核](../weyra/skill_judge.py)

### TUI 可视化审批闭环

在 Textual TUI（`weyra --project . --ui tui`）中，用户无需切出终端运行三条 CLI 命令，即可在聊天流内完成完整的人机协同审批闭环，同时保持与 `python -m weyra.skill_replay` 完全一致的安全边界与数据存储：

1. **非阻塞建议提示**：后台维护生成待审草稿后，状态栏独立显示 `💡 待审技能: N`（不与前台 `generating` 或后台 `🧬 演化` 互相覆盖），主消息流挂载非阻塞的 `SkillSuggestionCard`（不抢占输入框焦点，不干扰高危工具 `ApprovalModal`）。
2. **一屏通俗中文审阅（`SkillReviewModal`）**：点击 `[查看修改]` 或按 `F3` / `/skills` 打开待学习建议面板，弹窗展示：
   - **为什么学习 & 将学习什么**：用户反馈、系统分析及真实红/绿 Unified Diff（新建技能直接展示正文；基线漂移时告警并禁止提交）；
   - **预计验证范围（只读预览）**：复用 `SkillValidationGate.freeze_manifest()` / `resolve_plan()` 展示本次修复题、同技能历史回归题、独立验证题数量与 20,000 Token 隔离预算上限；
   - **回放补充表单**：当原轮次 `replayable=False` 时，提供独立复现任务与动态增删输入文件表单（含“允许修改此文件”勾选，空列表映射 `files: {}`）；
   - **四选一互斥验收标准**：`按要求检查（criteria）`、`检查固定文件答案（expected_artifacts）`、`检查 JSON 关键字段（expected_semantic_artifacts）`、`按综合要求检查（rubric）`；绝不暴露独立 `deterministic_only` 开关，防止静默跳过主观条件。优化器单次请求顺带提供的 `suggested_acceptance` 仅作“AI 建议，尚未确认”预填，绝不自动写入 Manifest；同时按与 `SkillValidationGate.__init__` 完全一致的语义前置检查全清单（含归档题与全局默认 `rubric`）是否需要 `[routes.skill_judge]`。
3. **严格权限、OCC 与独立资源隔离**：仅 `acceptEdits` / `bypassPermissions` 允许确认学习、拒绝草稿或启动验证，`default` / `plan` / `dontAsk` 只读查看。提交时在 `approval_lock` 内原子校验打开弹窗时绑定的 `review_snapshot` 与实时基线。验证任务仅等待前台空闲事件 `_foreground_idle_event` 并按项目串行执行（不等待包含自身的全局 `activity`），获取锁后再次复核权限模式与会话代数；验证使用独立 `SessionStore`、独立 `Budget(maintenance_limit=20000)` 与冻结 Runtime 快照，绝不污染前台账本或关闭共享 Runtime。
4. **真实验证报告与进程重启恢复**：验证期间状态栏展示 `⏳ 待验证` / `🧪 验证中`，完成后 `SkillValidationCard` 展示真实中文结论与可展开的**新旧技能逐题对照表**（区分 `当前修复`/`历史回归`/`独立改进`/`独立保护`，无独立验证题时明确显示“无独立验证题”，绝不泄露验证集答案或裁判原文）。进程重启后绝不伪造运行状态，而是基于持久化草稿与发布审计恢复为“上次技能验证未完成，可在技能面板继续验证”或“已发布”。

可零成本离线运行全部 4 个 TUI 审批演示场景（复用 `_DemoWritingProvider` 与 `_DemoJudge`）：

```bash
python -m weyra.demos --tui-skill-review learn_success
python -m weyra.demos --tui-skill-review user_reject
python -m weyra.demos --tui-skill-review regression_blocked
python -m weyra.demos --tui-skill-review reconstruct_replay
# 一次性复现全部 4 个场景并导出 SVG 屏幕快照
python -m weyra.demos --tui-skill-review all --capture-dir /tmp/weyra-tui-svgs
```

### 离线 SkillDiff 先验识别

```bash
python -m weyra.skilldiff_offline --project . --skill report-writing --topic 'formal progress reports'
```

命令独立于会话后台维护运行，会调用配置的模型。`main` 从主题生成 10 份草稿，显式配置的 `skill_judge` 逐份批量判定原文条目。只有 `SAME` 算覆盖，零覆盖才新增标记。首次顺利完成需 20 次识别请求，生成与评审按样本缓存并支持续跑。更换模型或服务端点会使用新的缓存。默认生成预览文件并返回路径。使用 `--apply` 时，项目内已有技能的标注候选须走 `validation_manifest`。原有人工标记继续受保护，在线维护本身没有额外的先验识别请求。 [命令入口](../weyra/skilldiff_offline.py) · [上游语义判定](https://arxiv.org/html/2611.25534v1)

Weyra 的技能召回使用本地 BM25 及中文单字、相邻双字滑窗。BGE-M3 的 Sparse 模式用模型生成稀疏词项权重。SkillDiff 的语义判定用于离线识别专家条款，属于文档标注流程。 [Weyra 分词与排序](../weyra/frontmatter.py) · [BGE-M3 模型卡](https://huggingface.co/BAAI/bge-m3)

### 单技能真实试点

2026-12-03 的本地试点用公开 `audit-ledger-sop` 的临时副本和 `deepseek-flash` 完成识别。10 份草稿和 10 份有效标签共用了 23 次物理请求，其中两次截断，一份有效判定在输出设置变化后重跑。配置相同的缓存复跑调用模型 0 次。预览保留 2 条原有 FOCUS，新增 5 条。对 DeepSeek 思考协议，识别命令在评审路由声明为非推理时显式关闭默认思考。 [公开样例](../benchmarks/skills_eval/run_benchmark.py) · [DeepSeek 思考模式文档](https://api-docs.deepseek.com/guides/thinking_mode/)

发布验证首次在 24 次请求的预算上限暂缓。随后用同一发布入口对一条固定用例做复核，共 10 次请求，旧版和候选版均通过 1/1，硬失败均为 0。门禁以 `no_validation_gain` 拒绝晋升，临时副本仍保留原版本。脚本模型的独立回归覆盖了有增益时的发布路径。

## 评测结果

评测结果严格区分三类证据：**工程回归**、**合成固定候选门禁对照**与**真实公开基准评测**，不混用口径。

### 1. 工程回归：30 轮技能维护、故障注入与写作演示

离线套件用 `ScriptedProvider` 驱动真实会话、工具、预算、演进存储与严格技能级验证组件。30 轮场景已迁移至 `strict-audit` 的技能级清单（1 道 `protected` + 1 道 `affected` 验证题，通过原生 `skill_invocation` 加载），从一个含四条专家规则的技能出发，30 轮依次注入删除专家条款、产物退化、表述改动和可通过验收的补丁。对照分支是按脚本周期删除规则的无护栏文本更新，用于检验保护机制。

![脚本压测结果，Weyra 保留 4/4 条专家规则，脚本删除对照保留 0/4。三十轮中 6 次条款删除被拦截、23 次候选因退化或无增益被拒、1 次晋升。](figures/skill-retention.png)

**图 2.** *30 轮脚本演进中的专家条款保留与候选处置。* 在进入验证的 24 个候选上，旧版与候选共进行 96 次用例结果查询，缓存命中 46 次。确定性用例共调用裁判模型 0 次。 [套件与夹具](../benchmarks/reliability/run_suite.py)

过渡版 `d5f5c86` 用自己的锚点和边界知识场景也达到了 100% 留存和一次有效晋升。12 月 7 日双路径重构后通过 194 项本地测试，12 月 8 日补齐 TUI 可视化审批闭环与 4 场景离线演示后通过 **224 项本地测试**（含 19 项 V2 双路径验收与 30 项 Service/TUI/E2E 专项回归）及 **6/6 类**故障注入。离线写作演示已升级为连续 3 轮运行时维护闭环（`1.0.0 → 1.0.1 → 1.0.2 → 1.0.3` 再回滚至 `1.0.4`），直接覆盖“验证集饱和后继续演进”与“突破原 2 道开发题上限”。 [基线验收汇总](project-evolution.md#当前基线验收汇总) · [V2 验收矩阵](../tests/test_skill_maintenance_v2.py) · [写作演示](../weyra/demos.py)

### 2. 合成固定候选门禁对照（Experiment 1）

本实验为零 API 本地合成夹具，两组共享同一固定候选和预设执行结果，仅检验发布决策与报告校验，不代表真实公开留出集得分。旧门禁组仅运行历史只读 `gate.evaluate()` 对照，新门禁组经严格 `EvolutionStore.maintain()` 发布。

| 组别 | 误晋升 | 有效晋升 | 验证用例相关性 | 暂缓率 | 真实公开留出通过率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 旧式无范围门禁（历史只读对照） | 3/6 | 1 | 10/12 (83.3%) | 0/6 (0.0%) | `N/A` |
| 技能级严格门禁（`optimization` 优化路径） | 0/6 | 1 | 10/10 (100.0%) | 2/6 (33.3%) | `N/A` |

对照脚本位于 [public_adapters.py](../benchmarks/skills_eval/public_adapters.py)。

### 3. 真实公开基准评测（Alibaba `skill-up` 与 SkillLearnBench）

| 公开基准 | 固定上游提交 | 当前状态与结果 |
| --- | --- | --- |
| Alibaba `skill-up` 原生规则判题冒烟 | `4eac9f12` | 代码通过 `go test -overlay` 直接运行上游 `exclude-dependencies.yaml` 原生判分器；未传入本地固定检出路径时返回 `unavailable`。 |
| SkillLearnBench 公开试点（11 实例、5 道留出题） | `726e1f79` | 已接入单题与留出集配对入口。容器从会话 SQLite 提取遥测，判定来自上游验证器实际写入的二元奖励。本次完成离线回归，真实公开配对结果仍为 `N/A`。 |

Alibaba 冒烟直接读取固定提交 `4eac9f12` 的 `exclude-dependencies.yaml` 并调用上游 Go 判分器。SkillLearnBench 使用固定提交 `726e1f79` 的 Docker runner 和原生验证器；Weyra 预定两个任务族共 11 个实例（2 开发、2 保护性验证、2 受影响验证、5 留出），运行需启动 Docker、安装上游宿主依赖 `json-repair` 并设置模型凭据（GitHub 任务另需 `GH_TOKEN`）。 [离线适配](../benchmarks/skills_eval/public_adapters.py) · [容器执行入口](../benchmarks/skills_eval/skilllearnbench_runner.py) · [Alibaba 夹具](https://github.com/alibaba/skill-up/blob/4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f/examples/code-stats/evals/cases/exclude-dependencies.yaml) · [SkillLearnBench 执行器](https://github.com/cxcscmu/SkillLearnBench/blob/726e1f79b96b0cb3d729d0e55a1c847e0b5353ae/core/eval_runner.py)

```bash
# 从源码仓库运行配对对照和 Alibaba 原生判题冒烟
python -m benchmarks.skills_eval.public_adapters --skill-up-repo /path/to/pinned-skill-up

# 运行一条 SkillLearnBench 试点用例，先设置 WEYRA_BENCH_MODEL
python -m benchmarks.skills_eval.public_adapters \
  --skilllearnbench-repo /path/to/pinned-SkillLearnBench \
  --task-family offer-letter-generator --instance instance-3 --model "$WEYRA_BENCH_MODEL" \
  --weyra-wheel /path/to/weyra-0.1.4-py3-none-any.whl --trials-dir /tmp/weyra-trials
```

可用 `--skill-dir` 指定技能快照。省略该选项会运行空技能基线。

配对入口使用同一个 Weyra wheel、模型和运行预算，调用同一个上游验证器。两组输入各自使用 `<根目录>/<任务族>/<技能目录>/SKILL.md` 布局，同目录的技能资源随快照复制。每次运行保存两组快照与逐题的 `paired-result.json`。通过率只统计两组都有有效判定的题，Token 对照还要求两组均有实际用量。

```bash
python -m benchmarks.skills_eval.public_adapters \
  --skilllearnbench-repo /path/to/pinned-SkillLearnBench --model "$WEYRA_BENCH_MODEL" \
  --weyra-wheel /path/to/weyra-0.1.4-py3-none-any.whl --trials-dir /tmp/weyra-trials \
  --baseline-root /path/to/baseline-snapshots --candidate-root /path/to/candidate-snapshots
```

### 五语言编码与失败后修复

2026-11-24 的 Aider Polyglot 评测冻结于运行时 `309acfb`，衡量两套提示与修复策略下的 Harness 表现。两组共享 GLM-5.3-Flash（high 推理、8,192 输出 Token 上限）、题面、`write_file`、无网络 Docker 判题与有界测试反馈。每次提交最多一次模型请求，最多两次正式提交。Weyra 首轮加入样例和接口核对说明，第二轮用当前实现、原始模板和最新诊断重建上下文。基线在第二轮延续会话。 [冻结协议](../benchmarks/polyglot/protocol.json) · [实际提示策略](../benchmarks/polyglot/policy.py) · [上游题库](https://github.com/Aider-AI/polyglot-benchmark/tree/7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f)

![五语言两轮通过率图，四门语言净增三题，Rust 持平。五语言合计 Weyra 122/168，最小工具循环基线 110/168。](figures/polyglot-final.png)

**图 3.** *五种后端及系统语言在两轮内的最终通过率。* 每行分母为对应语言的最终有效配对数。

| 语言 | 计划题数 | 首轮有效配对 | 首轮通过 Weyra / 基线 | 失败后修复 Weyra / 基线 | 最终有效配对 | 两轮通过 Weyra / 基线 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Python | 34 | 33 | 9 / 10 | **17/24** · 14/24 | 33 | **26** / 23 |
| Go | 39 | 37 | 12 / 15 | **16/26** · 10/23 | 37 | **27** / 24 |
| Rust | 30 | 29 | 10 / 11 | **10/20** · 8/18 | 28 | 19 / 19 |
| C++ | 26 | 26 | 5 / 8 | **17/21** · 11/18 | 26 | **22** / 19 |
| Java | 47 | 45 | 14 / 8 | 15/32 · 18/38 | 44 | **28** / 25 |
| **合计** | **176** | **170** | **50 / 52** | **75/123** · **61/121** | **168** | **122 / 110** |

两轮累计通过率 **72.62% 对 65.48%**，差 **7.14 个百分点**，相对提升 **10.91%**。首轮失败后的修复率 **60.98% 对 50.41%**，按原始分数相差 **10.56 个百分点**，相对提升 **20.95%**，其中 C++ 和 Python 的修复率达 **81.0%** 与 **70.8%**。最终配对的模型回报用量为 **1,043,788 对 1,208,984 Token**，少消耗 **13.66%**，由冻结报告的 `physical.actual` 按最终配对题 ID 复核。公开逐题 CSV 支持独立复算判定与配对统计。

首轮和最终配对各自采用两组都获得有效判定的题，8 道题因传输异常缺少最终配对。修复率按各组自己的首轮失败题作分母。最终独赢题数为 **31 对 19**，其余 **118** 题同结果，双侧精确 McNemar 检验 `p = 0.119`。 [逐题判定](../benchmarks/polyglot/results.csv) · [统计复算](../benchmarks/polyglot/report.py)

### 三域技能评测协议

三域在线评测入口覆盖审计台账、事件分诊、发布清单三类 SOP，每域 6 题，配对运行三组共 54 次任务。单轮无技能组检验公开任务输入，允许二次尝试的无技能组接收有界诊断，技能组同时看到目标和干扰技能摘要，任务指令引导按需查找 SOP。评价产物合规、目标激活、干扰误触发、轨迹以及请求用量。既有技能更新和空技能基线创建场景已迁移到技能级清单，本次发布完成了清单校验。结果解释以技能向任务提供的 SOP 信息为条件，资源开销按各组实际记录单独比较。 [三域评测入口](../benchmarks/skills_eval/run_benchmark.py)

## 运行与复现

下列技能示例放在 `.weyra/skills/report-writing/SKILL.md`，可在交互输入中写 `/report-writing 写一份日报`，也可执行 `weyra --project . '/report-writing 写一份日报'`。普通技能使用与后台自动维护分别配置。

```markdown
---
name: report-writing
description: Write a structured report for a formal project review.
when_to_use: Formal progress reviews and delivery summaries.
---
- **[FOCUS]** Check every cited figure against the supplied source files.
- Start a formal progress report with the decision and its supporting evidence.
```

需要自动维护时，先在项目内初始化或准备验证清单，并在 `weyra.toml` 的 `[skill_evolution]` 中填入 `validation_manifest`、开启 `enabled = true`（默认 `mode = "maintenance"` 允许从空清单起步；切换到 `mode = "optimization"` 则要求目标技能具备独立 `validation` 用例）。每条用例须包含 `id`、`skill_id`、`role`、`split`、`prompt`、`files` 与可验收产物或评分标准；启用含主观开发题或验证题的清单时，配置独立 `[routes.skill_judge]`。 [配置模板](../weyra.example.toml) · [测试夹具](../tests/test_skill_scoped_regression.py)

```bash
# 从零初始化空的 scoped 验证清单（不会覆盖已有清单，且限定在项目目录内）
python -m weyra.skill_replay init-manifest --project . --manifest .weyra/validation/evidence.json
```

若需要为 `optimization` 路径或保护性回归预先添加独立验证题，可按如下格式写入清单：

```json
{
  "cases": [
    {
      "id": "summary-active",
      "skill_id": "report-writing",
      "role": "affected",
      "split": "validation",
      "prompt": "Read data.txt and write only the ACTIVE record IDs to summary.txt.",
      "files": {"data.txt": "ID-1 ACTIVE\nID-2 ARCHIVED"},
      "expected_artifacts": {"summary.txt": "ID-1"},
      "deterministic_only": true
    }
  ]
}
```

在有编辑权限的会话中提供可复用的反馈后，后台会暂存候选与待审草稿。先用 `list` 查看草稿。以下例子适用于自动采集已齐全、且维护者确认输出应为 `ID-1` 的情况。

```bash
python -m weyra.skill_replay list --project . --status pending
# 将 DRAFT_ID 设为 list 返回的草稿 ID。
python -m weyra.skill_replay approve --project . --draft-id "$DRAFT_ID" --expected-artifacts-json '{"summary.txt": "ID-1"}'
python -m weyra.skill_replay resume --project . --draft-id "$DRAFT_ID"
```

采集不完整时，将可独立执行的任务和固定 UTF-8 输入写入 JSON 文件。例如：

```json
{
  "prompt": "从 data.txt 读取记录，将状态为 ACTIVE 的记录 ID 写入 summary.txt。",
  "files": {"data.txt": "ID-7 ARCHIVED\nID-4 ACTIVE\nID-9 ACTIVE"}
}
```

保存为 `reconstruction.json` 后，用原待审草稿 ID 审批和复跑。纯文本任务可提供 `"files": {}`，并使用 `--criteria` 或 `--rubric`。需要编辑输入时，用 `writable_input_paths` 列出可修改的文件，其余输入必须保持原样。

```bash
python -m weyra.skill_replay approve --project . --draft-id "$DRAFT_ID" \
  --reconstruction-json reconstruction.json \
  --expected-artifacts-json '{"summary.txt":"ID-4\nID-9"}'
python -m weyra.skill_replay resume --project . --draft-id "$DRAFT_ID"
```

使用 `/skill-history report-writing` 查看版本记录，使用 `/skill-rollback report-writing 1.0.0` 回滚。

本地全量离线验证命令：

```bash
python -m pip install -e '.[dev,tui]'
python -m pytest -q
python -m ruff check .
python benchmarks/reliability/run_suite.py --out /tmp/weyra-reliability.json
python benchmarks/polyglot/report.py
weyra demo --scenario writing --offline --project /tmp/weyra-writing
python scripts/verify_source.py
```

配置模型凭据与计价后，可通过 `python benchmarks/skills_eval/run_benchmark.py` 运行三域在线协议。程序在 `benchmarks/skills_eval/` 生成 `results.json` 和 `report.md`。SQLite 轨迹可用以下命令独立检查。

```bash
python -c 'from weyra.trace_audit import audit_session_db; print(audit_session_db("/path/to/project").to_dict())'
```

## 工程判断与已知局限

双路径重构的核心工程取舍是**按场景分离门禁职责，而非把离线训练门禁强加到在线维护**：`maintenance` 路径让日常用户反馈可以在空清单或饱和验证集上持续演进，并以当前修复必过 + 全量回归零退化 + `**[FOCUS]**` 保护守住不退化底线；`optimization` 路径继续保留 SkillOpt 的独立验证集严格提升标准。与常见静态技能加载器相比，Weyra 的差异在于版本维护与可复核发布；与研究优化器相比，Weyra 的工程价值在于将编辑、评分和保护机制放进有会话、权限、预算和恢复的实际运行时。

当前实现仍明确存在以下未解决局限（刻意不自创无依据启发式算法掩盖）：
- **长周期全量回归成本线性增长**：取消 2/4 题上限后，活跃回归题随使用持续累积，全量回归开销与题数线性相关，单次 `resume` 受 20,000 Token 预算上限保护（耗尽时 fail-closed 暂缓），长期治理依赖维护者按 `archived: true` 手工归档过时用例，后续需在有外部基准支撑的前提下引入抽样或分层回归策略。
- **防泄漏查重基于精确与路径规范化指纹**：能够拦截同输入改题号、改相对路径或空白变体，但尚未引入语义改写去重。
- **真实模型长程泛化尚未在公开基准完成实测**：本次交付的 224 项测试、3 轮写作演示与 4 场景 TUI 离线演示均为零 API 工程确定性验证；真实模型在多轮演进中的泛化效果仍需在冻结模型、任务与预算下通过外部公开基准（如 SkillLearnBench 配对评测）实测。
