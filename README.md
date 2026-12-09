<div align="center">

# Weyra

### 可追溯执行与验证驱动技能演进的 Python Agent Harness

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-orange.svg)](LICENSE)
[![CI](https://github.com/WenYuecheng/Weyra/actions/workflows/ci.yml/badge.svg)](https://github.com/WenYuecheng/Weyra/actions/workflows/ci.yml)

</div>

Weyra 把一轮 Agent 任务中的模型请求、工具操作、用户审批和会话状态写成可查询的执行记录。Agent 按需加载 `SKILL.md`，在后台根据反馈生成有界补丁。维护者可以核对自动采集的回放输入，也可以为多轮或外部工具任务重建回归用例。技能演进区分 `maintenance`（运行时故障驱动维护，默认）与 `optimization`（独立验证集严格优化）两条路径，发布和回滚都有版本快照及审计记录。

| 已验证的能力 | 结果 |
| --- | --- |
| **双路径维护与复跑** | 零 API 回归覆盖空清单初始化、零预设维护与新技能创建、fail-fast 当前修复、饱和验证集后连续 3 轮演进（`1.0.0 → 1.0.3` 及回滚 `1.0.4`）与全清单 `test` 防泄漏；审批后 `resume` 调用优化器 0 次。 |
| **TUI 技能可视化审批** | 非阻塞学习建议卡片、红/绿 Diff 审阅弹窗、预计验证范围、四选一互斥验收与 AI 预填建议、回放重建表单、独立 Session/Budget 验证队列及可展开逐题对照表；通过 30 项 Service/TUI/E2E 零 API 回归与 4 场景离线演示，完整保留 CLI。 |
| **技能级回归门禁** | 零 API 的 6 个合成场景中，旧门禁误晋升 3 次，技能级门禁误晋升 0 次。两组各晋升 1 次有效补丁。 |
| **技能演进护栏** | 离线 30 轮脚本压测保留 **4/4 条专家条款**，拦截 **6 次**条款删除与 **23 次**退化或无增益提议，晋升 **1 次**有效补丁。确定性门禁产生 **0 次裁判请求**，复用 **46 条**验证结果。 |
| **五语言编码修复** | GLM-5.3-Flash、最多两次提交，168 道最终有效配对题上 **122/168 对 110/168**，净增 **12 道**。首轮失败后的修复率为 **60.98% 对 50.41%**。 |
| **故障恢复与治理** | **6/6 类**离线故障注入通过，覆盖技能发布中断、工具中断、并发写入、附属文件漂移、审批策略变化和重启后预算恢复。 |
| **会话分支与项目记忆** | 离线回归覆盖分支摘要恢复与取消、记忆召回降级、原文证据校验、脱敏结果保留及并发写入。 |

技能演进和五语言评测的版本、对照、分母及复现命令见[技能演进技术报告与评测](docs/skill-evolution.md)。项目里程碑和本次发布核验见[项目演进与更新报告](docs/project-evolution.md#当前基线验收汇总)。

## 运行架构

```mermaid
flowchart LR
    client["Textual TUI · Python SDK"] --> service["WeyraAppService"]
    service --> agent["CodingAgent · AgentHarness"]
    cli["流式 CLI"] --> agent
    agent --> models["模型路由<br/>请求前预留 · Usage 结算"]
    agent --> tools["工具管道<br/>参数校验 · 权限审批 · 执行"]
    agent --> state["SQLite 会话<br/>事件 · 检查点 · 领域投影"]
    agent --> memory["项目记忆<br/>Markdown · 召回 · 证据溯源"]
    state --> evolution["后台技能维护<br/>有界补丁 · 反馈审批 · 双路径门禁"]
    evolution --> skills["SKILL.md 技能库"]
    skills --> agent
    classDef entry fill:#e8eefb,stroke:#48659a,color:#102441
    classDef core fill:#0c4374,stroke:#0c4374,color:#fff
    classDef support fill:#edf3f7,stroke:#6e8298,color:#102441
    classDef skill fill:#dff3ef,stroke:#317d70,color:#103d36
    class client,cli,service entry
    class agent core
    class models,tools,state,memory support
    class evolution,skills skill
```

- **长任务执行。** 执行循环支持轮中指令、后续队列、取消传播和有界重试。结构化检查点与工具长结果外置帮助保留任务约束，会话分支、领域投影和目标恢复让长任务可继续。
- **工具与成本治理。** 模型按用途路由，调用前预留 Token、调用次数和费用并按返回用量结算。工具通过统一管道执行参数校验、读写协调、审批后重检及可选多文件补丁。
- **受控技能演进。** 模型从 `<available_skills>` 取摘要，按需加载正文和资源，用户可在任务正文中用 `/<skill-name>` 显式调用。Weyra 将 SkillOpt 的编辑原语与严格优化门控、SkillDiff 的专家条款标注接入会话、权限、预算和版本存储，并按 `maintenance`（运行时故障驱动维护，默认）与 `optimization`（独立数据集严格优化）双路径运行。SQLite 只读审计可以核查技能暴露、激活与工具执行。

## 快速上手

环境为 Python 3.11+，支持 macOS / Linux。

```bash
git clone https://github.com/WenYuecheng/Weyra.git
cd Weyra
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[tui]'
```

### 无密钥演示

```bash
weyra --demo --project /tmp/weyra-cli-demo
weyra --demo --ui tui --project /tmp/weyra-tui-demo
weyra demo --scenario analysis --offline --project /tmp/weyra-analysis
weyra demo --scenario writing --offline --project /tmp/weyra-writing
python -m weyra.demos --tui-skill-review all --project /tmp/weyra-tui-review
python -m examples.sdk_service
```

离线演示由脚本模型响应驱动，调用真实工具、会话和权限组件。TUI 启动后可输入“读取 `.weyra/demo-fixture.txt` 并报告结果”。写作演示在离线模式下连续完成 3 轮运行时维护（`1.0.0 → 1.0.1 → 1.0.2 → 1.0.3`，依次补充叙事例外、自然对白与正式汇报风险小节，验证饱和后继续演进并突破原 2 题开发上限）后演示原子回滚（`1.0.4`）。

### 接入模型与使用技能

```bash
cp weyra.example.toml weyra.toml
cp .env.example .env
# 填写 .env 中的密钥，按端点规格调整 weyra.toml
weyra check-config --project .
weyra --project . --ui tui
# 也可从命令行提交单个任务
weyra "阅读项目并总结核心执行链路" --project .
```

将技能放在 `.weyra/skills/<name>/SKILL.md` 或项目共享目录 `.agents/skills/<name>/SKILL.md`。在交互式 CLI 或 TUI 输入 `/report-writing 总结本次检查`，即可提交任务并加载技能。也可以在任务正文中包含 `/report-writing`。自动维护需要具备编辑权限的会话与项目内验证清单（可用 `python -m weyra.skill_replay init-manifest --project . --manifest .weyra/validation/evidence.json` 初始化空清单）。清单用例声明 `skill_id`、`role`、`split`；默认 `maintenance` 模式允许空验证集或饱和验证集下继续演进，要求当前修复题由失败转通过且全量历史回归与现有验证零退化，`optimization` 模式保留 SkillOpt 独立验证集严格分数提升门禁。

在 Textual TUI（`weyra --project . --ui tui`）中，后台暂存待审草稿后会在对话流中挂载非阻塞的“学习建议”卡片，并在顶部状态栏提示 `💡 待审技能: N`。点击“查看修改”或按 `F3` / `/skills` 打开技能面板即可一站式查看真实 Diff、预计验证范围、核对 AI 预填或手写四选一验收标准（不可自动回放时同步补充复现表单），确认后在独立会话与 20,000 Token 维护预算中自动验证并展示可展开的新旧技能逐题对照表。命令行批处理与离线维护继续完整保留 `python -m weyra.skill_replay list / approve / resume` 入口。 [TUI 可视化审批与 CLI 命令](docs/skill-evolution.md#tui-可视化审批闭环) · [路由模板](weyra.example.toml) · [环境变量模板](.env.example)

可以独立运行 `python -m weyra.skilldiff_offline`，用 `main` 和显式 `skill_judge` 路由生成专家条款标注预览。缓存支持续跑。添加 `--apply` 后，先检查目标技能是否有可用的独立验收用例，再运行识别和发布验证。[命令与试点记录](docs/skill-evolution.md#离线-skilldiff-先验识别)

| 常用操作 | 入口 |
| --- | --- |
| 发送 / 换行（TUI） | `Enter` / `Shift+Enter` |
| 帮助 / 会话 / 技能 / 模型（TUI） | `F1` / `F2` / `F3` / `F4`，或使用 `/help`、`/sessions`、`/skills`、`/models` |
| 用量 / 费用 | `/usage`，TUI 也支持 `/cost` |
| 计划权限 / 上下文压缩 | `/plan on`、`/plan off`、`/compact` |
| 会话分支 / 派生 | `/tree`、`/branch [record] [--no-summary]`、`/fork` |
| 项目记忆 | `/memory [query]`、`/memory save <name> "<content>"` |
| 目标恢复 / 重新开始 | `/goal resume`、`/goal restart` |
| 技能历史 / 版本回滚 | `/skill-history <name>`、`/skill-rollback <name> <version>` |
| 取消任务 / 清空草稿 / 退出 | TUI 按 `Ctrl+C`，依当前状态执行。流式 CLI 使用 `/cancel` 或 `/quit` |

从 `/tree` 选取记录 ID 后，用 `/branch <record>` 切换分支。离开路径有可摘要的对话正文时，Weyra 将经筛查的摘录发给 `compression` 模型路由，并把生成的摘要保存在目标分支。模型调用计入会话用量。加上 `--no-summary` 可直接切换。摘要生成期间可用 `/cancel` 或在 TUI 按 `Ctrl+C`，继续留在原分支。

项目记忆存放在 `.weyra/memory/`。`--no-memory` 关闭召回、记忆工具和 `/memory`。在 `acceptEdits` 或 `bypassPermissions` 模式下，根 Agent 默认每 10 个已完成用户轮次发起一次后台复盘。使用 `--memory-nudge-interval 0` 可单独关闭复盘。

## 实际运行截图

截图来自 Textual 应用的离线运行，展示工作区读取、工具卡片、权限审批、会话持久化以及技能演化可视化审批闭环。

![Weyra Textual 主界面，含输入区、快捷键和状态栏](docs/screenshots/01-welcome.png)

<details>
<summary>文件工具、权限审批、会话与帮助</summary>

![文件读取、工具卡片与回复](docs/screenshots/02-tool-workflow.png)

![显示工具名称与参数的写入审批弹窗](docs/screenshots/03-approval.png)

![持久化会话选择界面](docs/screenshots/04-sessions.png)

![快捷键和命令帮助面板](docs/screenshots/05-help.png)

</details>

<details>
<summary>技能演化 TUI 可视化审批、回放重建、回归拦截与逐题对照报告</summary>

![非阻塞技能学习建议卡片与状态栏待审提示](docs/screenshots/06-skill-suggestion.png)

![技能学习审阅弹窗：红绿 Diff、预计验证范围与 AI 预填验收标准](docs/screenshots/07-skill-review-modal.png)

![验证通过并原子发布：可展开的新旧技能逐题对照证据表](docs/screenshots/08-skill-validation-passed.png)

![不可自动回放时的可视化回放重建表单](docs/screenshots/09-skill-reconstruct.png)

![受保护回归用例未通过时门禁拦截并保留原技能](docs/screenshots/10-skill-regression-blocked.png)

![F3 / /skills 技能目录与待学习建议分阶段管理面板](docs/screenshots/11-skills-pending-panel.png)

</details>

这些截图可用 `python scripts/capture_readme.py` 与 `python scripts/capture_skill_review_screenshots.py` 复现，需安装 `.[tui,screenshots]` 与 Playwright Chromium。

## 源码与许可

运行时位于 [`weyra/core`](weyra/core)，编码应用装配位于 [`weyra/coding`](weyra/coding)，应用服务见 [`weyra/service.py`](weyra/service.py)，模型协议适配和路由见 [`weyra/llm`](weyra/llm)。项目采用 [MIT License](LICENSE)，移植的实现、保留的提示词与相应许可证见[第三方声明](THIRD_PARTY_NOTICES.md)。
