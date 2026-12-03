# Weyra 技能演进技术报告与评测

**重构对照快照** [`50f11f0`](https://github.com/WenYuecheng/Weyra/commit/50f11f06c19c1117d9cb7db56a95b253f19d943a) · **技能运行机制** 含 2026-11-29 的调用与验证修正 [`139621c`](https://github.com/WenYuecheng/Weyra/commit/139621c33b2de63f3776c60481fbf75283c21b84)

分支摘要、项目记忆与当前工程回归见[项目演进与更新报告](project-evolution.md)。

## 摘要

持续使用的 Agent 需要吸收稳定的工作方法，也需要保住专家已写入的业务约束。Weyra 将技能使用与版本维护接入同一执行链。模型按需加载技能，后台维护从交互证据生成有界补丁，由固定用例检验收益，通过后再进行版本化发布。新版将编辑、评分和专家条款标注收敛到两组可追溯的开源实现，同时保留 Weyra 的会话、权限、预算、发布与恢复机制。离线 30 轮脚本测试保留全部 4 条专家条款，晋升 1 个改善固定验收结果的补丁，确定性验证使用 0 次裁判请求。真实模型编码能力另有 168 道五语言有效配对题的系统级结果。

## 技术演进

| 阶段 | 设计演进 | 可核查来源 |
| --- | --- | --- |
| 10 月下旬 · 技能从可加载走向可维护 | 技能快照与资源指纹、局部 `replace` / `append`、知识备注及版本发布成形。随后加入用户原任务快照、有界重放和验证缓存，支持将当前修正放回原任务检验。 | [核心发布 `2b6357a`](https://github.com/WenYuecheng/Weyra/commit/2b6357a) · [重放 `69ca779`](https://github.com/WenYuecheng/Weyra/commit/69ca779) |
| 11 月上中旬 · 运行时具备可靠的执行边界 | 模型步骤和工具准入收敛到统一路径，领域投影、目标恢复和审批后的策略重检为长任务与技能维护提供宿主能力。 | [后端收敛 `3161933`](https://github.com/WenYuecheng/Weyra/commit/3161933) · [应用发布 `f649c8b`](https://github.com/WenYuecheng/Weyra/commit/f649c8b) |
| 11 月 24–25 日 · 冻结编码评测 | 公开五语言逐题判定、固定协议和离线复算，建立任务级对照与失败后修复的评估口径。 | [PR #5](https://github.com/WenYuecheng/Weyra/pull/5) · [重构前快照 `2d28829`](https://github.com/WenYuecheng/Weyra/commit/2d288297381cdf3e7330651e79e26020799a37fc) |
| 11 月 26 日 · 增加演进护栏 | 在原有重放之上引入专家锚点、被拒编辑记录、无技能创建对照和 SQLite 只读轨迹审计，加入故障注入与 30 轮离线测试。 | [过渡版 `d5f5c86`](https://github.com/WenYuecheng/Weyra/commit/d5f5c865334ef99b4040476a142d62fa4cdd5847) |
| 11 月 27 日 · 统一调用与演进实现 | 引入 SkillOpt 和 SkillDiff 的固定版本实现，统一模型加载、用户显式调用、结构化编辑、验证评分与发布记录。 | [重构 `6cada82`](https://github.com/WenYuecheng/Weyra/commit/6cada822fb48d6c1e1fd0f93266c7f77ba087019) · [配置同步 `50f11f0`](https://github.com/WenYuecheng/Weyra/commit/50f11f06c19c1117d9cb7db56a95b253f19d943a) |
| 11 月 29 日 · 修正交互调用与验证缓存 | CLI 与 TUI 将行首技能调用提交为用户任务。单用例执行异常会暂停晋升，后续验证仍可复用其他已完成用例的结果。 | [修正 `139621c`](https://github.com/WenYuecheng/Weyra/commit/139621c33b2de63f3776c60481fbf75283c21b84) |

### 新旧机制对照

| 维度 | 重构前 `2d28829` | 过渡版 `d5f5c86` | 新版 `50f11f0` |
| --- | --- | --- | --- |
| 技能发现与调用 | 默认项目与用户根目录，词法召回与工具加载 | 扩展技能元数据、证据和过程审计 | 项目共享根、调用方分流、`<available_skills>`、`/<skill-name>` 和同一正文渲染 |
| 维护目标 | 显式 ID、使用记录、名称或别名匹配、词法回退 | 继承级联定位并扩充轨迹证据 | 协调器优先用显式 ID 或上一轮唯一激活记录，多个激活项时弃权。BM25 用于目录召回，无预选目标时由提议处理分支决定后续动作 |
| 编辑与负反馈 | 自定义两种操作及固定条数、字符限制，独立知识备注 | 自定义补丁加 `[ANCHOR]`、边界知识保护和被拒缓冲 | SkillOpt 四种原语、可配操作数调度、逐条应用报告、被拒编辑回流。SkillOpt-Sleep 的 `LEARNED` 写入另有存储接口 |
| 专家知识保护 | 精确匹配编辑目标，业务规则由回归用例覆盖 | 手工专家锚点与边界知识 | SkillDiff 切分 Markdown 项，对给定先验样本做词法覆盖标注，维护入口检查受保护条款文本 |
| 验证对象 | 当前反馈任务的有界重放，加独立样本与缓存 | 保留重放，引入确定性短路和无技能创建对照 | 固定清单隔离执行，复用基于内容寻址的结果。候选评分须超过当前分数，并保持单题执行硬检查 |
| 发布与可观测性 | 内容哈希、版本归档、乐观并发检查及恢复 | 增加故障注入、过程统计与技能采用记录 | 提案、验证和发布关联到事件 ID，保留原子替换、版本归档、恢复与显式回滚，SQLite 审计可独立运行 |

以 `skills.py`、`online_skill_evolution.py`、`skill_evolution.py`、`skill_judge.py` 和旧重放模块为统计范围，Weyra 自研技能核心从 **3,386 行收敛为 2,369 行（−30.0%）**。计入 **1,041 行**固定来源的 SkillOpt / SkillDiff 移植代码后为 **3,410 行**。统计含注释与空行，以 `git show <revision>:<file> | wc -l` 计数。它说明自研职责从重复实现收敛到协议和发布编排。

## 运行机制

图 1 从一次任务进入开始展示技能使用和维护。前台持有当前技能快照，后台沿自己的预算作用域生成、验证并登记候选版本。两条路径都向会话写入可查询事件。

```mermaid
flowchart TD
    catalog["发现 SKILL.md<br/>保存技能快照"]
    catalog --> model["模型读取目录摘要<br/>按需调用 skill 工具"]
    catalog --> user["任务内指定 /技能名<br/>注入技能正文"]
    model --> run["任务执行与 SQLite 事件"]
    user --> run
    run --> audit["只读轨迹审计"]
    run --> evidence["后续输入触发维护<br/>加入交互与执行证据"]
    evidence --> edit["SkillOpt 生成补丁<br/>检查 FOCUS 条款"]
    edit --> check["固定用例验收<br/>产物断言或换序裁判"]
    check -->|分数提升且硬检查满足| publish["发布新版本<br/>保存快照供回滚"]
    check -->|退化或无增益| feedback["记录拒绝原因<br/>回流后续维护"]
    publish --> catalog
    classDef entry fill:#e8eefb,stroke:#48659a,color:#102441
    classDef gate fill:#0c4374,stroke:#0c4374,color:#fff
    classDef verified fill:#dff3ef,stroke:#317d70,color:#103d36
    classDef data fill:#edf3f7,stroke:#6e8298,color:#102441
    class catalog,model,user entry
    class check gate
    class publish,feedback verified
    class run,audit,evidence,edit data
```

**图 1.** *技能披露、后台维护及版本发布。* 实线表示运行时中的信息流和条件分支。

### 发现、披露与调用

默认按 `.weyra/skills` → `.agents/skills` → `~/.weyra/skills` → `~/.agents/skills` → 项目旧目录 `skills` 解析优先级。传入 `skill_dirs` 时，该列表占用用户目录的位置。扫描支持类别子目录，并在同一根目录内报告重名。正文以 `SKILL.md` 和受支持的 frontmatter 字段组织。Weyra 采用 Agent Skills 的目录格式与渐进披露惯例，并参考 DeepSeek Harness 的调用协议以及 Pi、Hermes 的目录和资源设计。 [发现源码](../weyra/skills.py) · [Agent Skills 规范](https://agentskills.io/specification) · [DeepSeek Harness 技能工具](https://github.com/deepseek-ai/deepseek-harness/tree/ce7073d51254c26cd63b22a60835b8f948deb447/packages/skill/tool-skill) · [Pi 技能](https://github.com/earendil-works/pi/blob/4270522473e677ddba7b093caa0064a3df51d459/packages/coding-agent/docs/skills.md) · [Hermes 技能工具](https://github.com/NousResearch/hermes-agent/blob/590af66a58c2b3eb3c5edd1dcfefa09c625ae18a/tools/skills_tool.py)

工作区资源刷新通过带版本的消息发布完整可见摘要。常规轮次的技能准备另有任务候选提示，模型可见技能超过 8 个时用 BM25 取至多 5 个匹配项。模型发起 `skill(name)` 后加载正文，资源可经 `skill(name, file_path=…)` 或已加载快照上的 `skill_resource` 读取，读取时校验目录、符号链接与 SHA-256 指纹。运行时在任务正文中识别空白边界内的 `/<skill-name>` 并注入技能正文。交互式 CLI 与 TUI 支持行首技能调用，内置命令优先。运行中的会话将行首技能任务排进后续轮次，届时按任务加载技能。`disable-model-invocation` 与 `user-invocable` 控制各自的调用入口。 [命令与技能分流](../weyra/session_commands.py) · [资源刷新](../weyra/coding/resources.py) · [轮次准备](../weyra/coding/lifecycle.py) · [工具注册](../weyra/coding/agent.py)

### 有界编辑、专家条款与发布

当演进启用且会话具备编辑权限，后续输入与上一轮交互形成反馈窗口，记录实际用到的技能及工具失败摘要。维护模型接收现行正文、内容哈希、`edit_budget`、`focus_items` 和近期被拒编辑。操作使用 `append`、`insert_after`、`replace`、`delete`，可用 `constant`、`linear`、`cosine` 或 `autonomous` 调整每次允许的编辑条数。现有技能的后台候选在验证之前须通过专家条款文本保留检查，标注根据提供的模型先验文本计算词法覆盖，可用 `annotate_skilldiff()` 写入 `**[FOCUS]**`。 [后台协调](../weyra/online_skill_evolution.py) · [存储与保护](../weyra/skill_evolution.py) · [SkillOpt](https://doi.org/10.48550/arXiv.2605.23904) · [SkillDiff](https://arxiv.org/abs/2611.25534)

验证在独立临时工作区以受限工具重跑同一清单。当前版是更新的参照，新建技能用无技能分支作参照。固定产物可按文本、JSON 内容或 JSON 子集验证，同时检查输入保护、产物路径、轮次完成与技能加载。确定性用例直接评分。需要主观评分时通过显式 `skill_judge` 路由提交匿名 A/B 与 B/A，结论不一致的用例弃权。可复用的验收结果按技能、资源、用例和路由配置计算缓存指纹。执行异常记录在当次验证报告中，并暂停晋升。下一次验证重跑异常用例，复用已完成的验收结果。候选进入发布时再次检查正文和资源快照，写入版本与审计记录。 [验证器与缓存](../weyra/skill_judge.py) · [分数准入](../weyra/skillopt_vendor/gate.py) · [换序评审研究](https://doi.org/10.48550/arXiv.2306.05685)

Weyra 的集成工作集中在从任务事件提取证据、固定候选身份、在共同预算下验证，以及保证落盘后的版本可恢复。发布先记录 `prepared` 再原子替换文件。启动时按现存内容指纹修复确认已发布的记录，或将中断与冲突写成明确状态。回滚读取归档正文并以新版本发布。`audit_session_db()` 通过 SQLite `mode=ro` 输出目录暴露、按任务召回、激活及显式调用，并统计工具错误、编辑后的检查信号和未闭合操作。审计对执行行为计数，任务质量由独立测试或产物断言判定。 [发布与恢复](../weyra/skill_evolution.py) · [只读审计](../weyra/trace_audit.py) · [第三方版本与许可证](../THIRD_PARTY_NOTICES.md)

## 评测结果

### 30 轮技能维护与故障注入

离线套件用 `ScriptedProvider` 驱动真实会话、工具、预算、演进存储与验证组件。演进场景从一个含四条专家规则的技能出发，使用两条固定 JSON 产物验收用例，30 轮依次注入删除专家条款、产物退化、表述改动和可通过验收的补丁。对照分支是按脚本周期删除规则的无护栏文本更新，用于检验保护机制。

![脚本压测结果，Weyra 保留 4/4 条专家规则，脚本删除对照保留 0/4。三十轮中 6 次条款删除被拦截、23 次候选因退化或无增益被拒、1 次晋升。](figures/skill-retention.png)

**图 2.** *30 轮脚本演进中的专家条款保留与候选处置。* 在进入验证的 24 个候选上，旧版与候选共进行 96 次用例结果查询，缓存命中 46 次。确定性用例共调用裁判模型 0 次。 [套件与夹具](../benchmarks/reliability/run_suite.py)

过渡版 `d5f5c86` 用自己的锚点和边界知识场景也达到了 100% 留存和一次有效晋升。新版以更短的自研核心保留了相同量级的护栏表现，两套夹具各自验证代码路径。最新工程回归中，**6/6 类**故障注入通过。只读审计还识别了干净轨迹与含错误循环、未校验完成声明的轨迹。独立写作演示用换序裁判发布 `1.0.1`，然后以 `1.0.2` 回滚到原正文。 [故障与审计回归](../tests/test_reliability_benchmarks.py) · [写作演示](../weyra/demos.py)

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

当前在线评测入口覆盖审计台账、事件分诊、发布清单三类 SOP，每域 6 题，配对运行三组共 54 次任务。单轮无技能组检验公开任务输入，允许二次尝试的无技能组接收有界诊断，技能组同时看到目标和干扰技能摘要，任务指令引导按需查找 SOP。评价产物合规、目标激活、干扰误触发、轨迹以及请求用量。另有既有技能更新和无技能基线新建的验证场景。结果解释以技能向任务提供的 SOP 信息为条件，资源开销按各组实际记录单独比较。 [三域评测入口](../benchmarks/skills_eval/run_benchmark.py)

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

需要自动维护时，在项目内保存固定验证清单，并将路径填入 `[skill_evolution].validation_manifest`，设置 `enabled = true`。每个用例提供 `id`、`prompt`、`files` 和可验收产物，确定性用例可声明 `deterministic_only = true`。主观用例配置 `rubric` 及独立的 `[routes.skill_judge]`。在有权限的交互会话中提供持续适用的反馈，可用 `/skill-history report-writing` 与 `/skill-rollback report-writing 1.0.0` 查看历史和回滚。 [配置模板](../weyra.example.toml) · [测试中的验证清单](../tests/test_skill_evolution_2026.py)

```bash
python -m pip install -e '.[dev,tui]'
python -m pytest -q
python benchmarks/reliability/run_suite.py --out /tmp/weyra-reliability.json
python benchmarks/polyglot/report.py
weyra demo --scenario writing --offline --project /tmp/weyra-writing
python scripts/verify_source.py
```

配置模型凭据与计价后，可通过 `python benchmarks/skills_eval/run_benchmark.py` 运行三域在线协议。程序在 `benchmarks/skills_eval/` 生成 `results.json` 和 `report.md`。SQLite 轨迹可用以下命令独立检查。

```bash
python -c 'from weyra.trace_audit import audit_session_db; print(audit_session_db("/path/to/project").to_dict())'
```

## 工程判断

新版的实质改进是**在发布之前把技能变更变成可检查的实验**。一次真实执行可以追到激活的技能，一项候选修改可以追到两组验收和版本记录。与常见静态技能加载器相比，Weyra 的差异在于版本维护与可复核发布。与研究优化器相比，Weyra 的工程价值在于将编辑、评分和保护机制放进有会话、权限、预算和恢复的实际运行时。旧版把原任务快照纳入验证。新版让用户反馈驱动提议、由项目固定清单验收，更适合团队共享技能与重复执行合同测试。面向个性化任务，可为真实纠正设计独立用例，并将旧行为覆盖纳入同一验证清单。直接衡量真实模型上的新旧技能收益时，合适的实验是冻结模型、任务、SOP 信息、资源与预算，并在同一批新任务上配对复测，记录任务通过、条款保留、模型用量及晋升决策。
