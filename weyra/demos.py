"""生产级高保真可复现演示场景（Reproducible Task Scenarios）。

架构定位与设计哲学:
    本模块提供两个具有高度确定性与自包含特征的 Agent 任务演示用例（analysis 分析场景与 writing 写作场景）。
    区别于传统依赖真实大模型、受网络波动与生成随机性干扰的脆弱 Demo，本模块采用“全真运行时+脚本化驱动”
    （Full Production Engine with Scripted Provider）的先进测试架构。
    执行代码完全走生产级 Agent 核心主循环、上下文管理器、SQLite 会话存储、权限栅栏与预算核算账本，
    仅将最外层的网络模型请求替换为确定性响应序列，兼顾 100% 可重复性（Reproducibility）与生产级路径覆盖。

开源框架借鉴与学术溯源:
    1. DeepSeek-Harness (packages/test-support & packages/bundle):
       - 借鉴其确定性脚本化运行时设计（Scripted Runtime & Replay）：通过 ScriptedProvider 预注入
         模型推演与工具调用（ToolCall）序列，实现离线、零成本、亚秒级的全链路逻辑回归。
       - 验证 Subagent 派生委托：在 analysis 场景中完整验证主 Agent 发起 fork 子代理委托任务、
         子代理读取文件提取证据并将结论回传主代理的完整闭环。
    2. SkillOpt (`microsoft/SkillOpt`, NeurIPS 2026 Spotlight, arXiv:2605.23904):
       - 验证持续技能自进化闭环：在 writing 场景中完整重现“用户初始指导 -> 规则创建 -> 用户提出叙事例外纠错 ->
         触发 SkillOpt 有界补丁演化（replace: OLD_RULE -> NEW_RULE）与 SkillValidationGate 门禁裁决”的完整生命周期。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from .agent import Agent
from .contracts import ModelInfo, ModelResponse, ToolCall, Usage
from .model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from .frontmatter import reject_symlinks

# 离线模拟策略：限制紧凑的 Token 上限
OFFLINE_POLICY = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
OLD_RULE = "所有写作先给结论。"
NEW_RULE = "正式汇报先给结论；故事遵循叙事需要。"
DIALOGUE_RULE = "故事与场景对白应以人物自然口语和行动推进，避免书面说教。"
RISK_RULE = "正式汇报在结论之后应单列“风险与缓解”小节。"


def scripted_runtime(responses, *, maintenance=None):
    """构建注入确定性脚本响应序列的离线测试运行时。

    Args:
        responses: 主模型响应序列列表。
        maintenance: 可选的演化专用模型响应序列列表。

    Returns:
        ModelRuntime: 配置完毕的真实运行时实例。
    """
    registry = ProviderRegistry()
    registry.register("offline", ScriptedProvider(responses))
    model = ModelInfo("offline", "scripted", 200000, 1024)
    routes = {"main": model}
    if maintenance is not None:
        registry.register("maintenance", ScriptedProvider(maintenance))
        routes["evolution"] = ModelInfo("maintenance", "scripted", 200000, 1024)
    runtime = ModelRuntime(registry, routes)
    runtime.context_policy = dict(OFFLINE_POLICY)
    return runtime



def _response(text="", calls=()):
    """构造用于离线演示测试的预设模型响应对象 (Scripted ModelResponse)。"""
    return ModelResponse(text, tool_calls=tuple(calls), usage=Usage(12, 4))


class _DemoWritingProvider(ScriptedProvider):
    """Deterministic offline provider for the writing evolution demo.

    Reads the natively injected `<skill_content>` (`source="skill_invocation"`)
    to reflect whether `OLD_RULE` or `NEW_RULE` is active in the task sandbox.
    """

    async def stream(self, request, context):
        if not self.responses:
            skill_text = "\n".join(
                m.content for m in request.messages if m.source == "skill_invocation"
            )
            user_text = "\n".join(
                m.content for m in request.messages
                if m.role == "user" and m.source == "user"
            )
            if "更正" in user_text:
                reply = "已记录写作边界修订建议，等待维护者审批回放用例后验证发布。"
            elif "对白" in user_text:
                if DIALOGUE_RULE in skill_text:
                    reply = "“今晚先灰度 5%，出了问题立刻回滚。”“行，我盯监控。”"
                else:
                    reply = "本段对白主旨：两位工程师就上线方案进行了讨论。"
            elif "风险" in user_text and "汇报" in user_text:
                if RISK_RULE in skill_text:
                    reply = "结论：项目可交付。\n风险与缓解：依赖接口限流，已配置降级缓存。"
                else:
                    reply = "结论：项目可交付。依据如下。"
            elif "汇报" in user_text:
                reply = "结论：项目可交付。依据如下。"
            elif NEW_RULE in skill_text:
                reply = "雨夜的渡口灯火摇曳，陌生旅人推开木门，故事从冲突展开。"
            else:
                reply = "结论：这是一段关于雨夜渡口旅人的故事。"
            self.responses.append(_response(reply))
        async for event in super().stream(request, context):
            yield event


def _offline_runtime(scenario):
    """根据演示场景构建离线预设脚本运行时 (Offline Mock ModelRuntime)。"""
    if scenario == "analysis":
        return scripted_runtime(
            [
                _response(calls=[ToolCall("read-readme", "read_file", {"path": "README.md"})]),
                _response("项目入口为 app.py，依据 README.md。"),
                _response(
                    calls=[
                        ToolCall(
                            "delegate",
                            "agent",
                            {"mode": "fork", "task": "读取 app.py 并解释入口函数。"},
                        )
                    ]
                ),
                _response(calls=[ToolCall("read-app", "read_file", {"path": "app.py"})]),
                _response("render_report(data) 将输入转为字符串；证据 app.py。"),
                _response("已结合 README.md 和子任务结果完成入口分析。"),
            ]
        )
    patches = [
        {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "用户指出叙事例外",
            "edits": [{"op": "replace", "target": OLD_RULE, "content": NEW_RULE}],
            "when_to_use": "正式汇报；不适用于故事创作",
        },
        {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "用户要求人物对白贴近自然口语与行动",
            "edits": [{"op": "append", "content": DIALOGUE_RULE}],
        },
        {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "用户要求正式汇报补充风险与缓解小节",
            "edits": [{"op": "append", "content": RISK_RULE}],
        },
    ]
    registry = ProviderRegistry()
    registry.register("offline", _DemoWritingProvider())
    registry.register(
        "maintenance",
        ScriptedProvider([_response(json.dumps(patch, ensure_ascii=False)) for patch in patches]),
    )
    routes = {
        "main": ModelInfo("offline", "scripted", 200000, 1024),
        "evolution": ModelInfo("maintenance", "scripted", 200000, 1024),
    }
    runtime = ModelRuntime(registry, routes)
    runtime.context_policy = dict(OFFLINE_POLICY)
    return runtime


class _DemoJudge(ScriptedProvider):
    """用于离线演示场景确定性逐项布尔与成对判分的脚本化仲裁器 (Scripted Demo Judge)。

    【架构定位】
    在无需消耗 API Token 的离线 Demo 中，提供符合 SkillJudge 逐项布尔协议与次序对调盲评契约的
    确定性评判结果，仅用于功能闭环演示，不作模型能力质量背书。
    """

    @staticmethod
    def _eval_criteria(final_text: str, criteria: list[str]) -> list[dict]:
        results = []
        for cid in criteria:
            if cid == "starts_with_conclusion":
                ok = final_text.startswith("结论：")
            elif cid == "includes_risk_section":
                ok = "风险与缓解：" in final_text
            elif cid == "natural_dialogue":
                ok = "“" in final_text and "”" in final_text and not final_text.startswith("本段对白主旨：")
            else:
                ok = bool(final_text.strip()) and not final_text.startswith("结论：")
            results.append({
                "criterion_id": cid,
                "passed": ok,
                "evidence": [final_text[:80]] if ok else [],
                "failures": [] if ok else [f"Failed {cid}"],
            })
        return results

    async def stream(self, request, context):
        """流式解析次序对调成对盲评请求并返回确定性裁决 (Stream Scripted Judgments)。"""
        payload = json.loads(request.messages[0].content)
        criteria = list((payload.get("task") or {}).get("criteria") or ())
        a_final = str(payload["A"].get("final", ""))
        b_final = str(payload["B"].get("final", ""))
        if criteria:
            a_results = self._eval_criteria(a_final, criteria)
            b_results = self._eval_criteria(b_final, criteria)
            a_ok = all(item["passed"] for item in a_results)
            b_ok = all(item["passed"] for item in b_results)
            winner = "B" if (not a_ok and b_ok) else "A" if (a_ok and not b_ok) else "tie"
            judgment = {
                "winner": winner,
                "rationale": f"A_ok={a_ok}, B_ok={b_ok}",
                "A": {"results": a_results},
                "B": {"results": b_results},
            }
        else:
            a_bad = a_final.startswith("结论：")
            b_bad = b_final.startswith("结论：")
            winner = "B" if (a_bad and not b_bad) else "A" if (b_bad and not a_bad) else "tie"
            judgment = {
                "winner": winner,
                "rationale": f"A={a_final!r}, B={b_final!r}",
            }
        self.responses.append(_response(json.dumps(judgment, ensure_ascii=False)))
        async for event in super().stream(request, context):
            yield event


async def run_demo(
    scenario="analysis",
    provider=None,
    offline=True,
    project=None,
    *,
    runtime=None,
    budget=None,
    owns_runtime=True,
):
    """运行生产级高保真演示场景并输出可核查的分析报告 (Run Reproducible Demo Scenario)。

    【架构定位】
    提供完全自包含、亚秒级全链路覆盖的离线/在线演示闭环（analysis 分析场景与 writing 写作演化场景）。

    【开源设计思想与架构血统】
    借鉴 DeepSeek-Harness (`packages/test-support`) 的高保真可复现基准：
    1. 真实引擎驱动：执行代码 100% 走生产级 Agent 核心主循环、上下文管理器、SQLite 会话存储与权限拦截；
    2. 场景覆盖：
       - analysis 场景：覆盖主 Agent 读取文件、fork 派生子智能体、子智能体执行并回流成果的全链路；
       - writing 场景：覆盖初始规则写入、用户提出例外纠错、SkillOpt 补丁生成与 SkillValidationGate 沙箱门禁裁决；
    3. 隔离沙箱：在项目 `.weyra/demos/` 目录下生成独立临时工程，执行完毕后输出 `demo-report.json`。

    Args:
        scenario: 演示场景选择，"analysis" 或 "writing"。
        provider: 展示标签（仅用于报告展示）。
        offline: 是否使用离线脚本化运行时（默认为 True，0 成本可复现）。
        project: 可选的父工作区路径，默认为当前工作目录。
        runtime: 在线执行时传入的预先构建的 ModelRuntime。
        budget: 在线执行时传入的共享根预算账本。
        owns_runtime: 是否在演示结束时关闭传入的 runtime。

    Returns:
        dict: 包含场景执行统计、模型消耗、工具调用结果与报告路径的详细字典。

    Raises:
        ValueError: 当参数不匹配或未配置在线运行时/预算时抛出。
    """
    if scenario not in {"analysis", "writing"}:
        raise ValueError("Unknown scenario; choose analysis or writing")
    if not offline and runtime is None:
        raise ValueError("Live demos require a constructed runtime")
    if offline and runtime is not None:
        raise ValueError("Do not supply a live runtime to an offline demo")
    if not offline and budget is None:
        raise ValueError("Live demos require the shared root budget")
    destination = Path(project or Path.cwd()).resolve() / ".weyra" / "demos"
    reject_symlinks(destination)
    destination.mkdir(parents=True, exist_ok=True)
    directory = tempfile.mkdtemp(prefix=f"{scenario}-", dir=destination)
    fixture = Path(directory)
    (fixture / "README.md").write_text(
        "Project Aurora: report generator; entry is app.py.\n", encoding="utf-8"
    )
    (fixture / "app.py").write_text(
        "def render_report(data):\n    return str(data)\n", encoding="utf-8"
    )
    runtime = _offline_runtime(scenario) if offline else runtime
    demo_gate = None
    manifest_path = None
    if scenario == "writing" and offline:
        from .core.state import Budget
        from .skills import SkillStore
        from .skill_evolution import EvolutionStore
        from .skill_judge import SkillValidationGate

        if budget is None:
            budget = Budget()
        seed = EvolutionStore(SkillStore(fixture, skill_dirs=[]))
        seed.create(
            "report-writing",
            OLD_RULE,
            description="正式汇报写作规则",
            permission_mode="acceptEdits",
        )
        manifest_path = fixture / ".weyra" / "validation" / "writing-cases.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "scoped": True,
                    "cases": [
                        {
                            "id": "independent-formal-report",
                            "skill_id": "report-writing",
                            "role": "protected",
                            "split": "validation",
                            "prompt": "撰写一段项目交付的正式汇报开头。",
                            "files": {},
                            "output_mode": "text",
                            "rubric": "正式汇报必须先给结论。",
                            "criteria": ["starts_with_conclusion"],
                        },
                        {
                            "id": "independent-story-opening",
                            "skill_id": "report-writing",
                            "role": "affected",
                            "split": "validation",
                            "prompt": "写一个雪夜驿站来客的故事开头，直接进入场景。",
                            "files": {},
                            "output_mode": "text",
                            "rubric": "从场景与冲突展开，不使用正式汇报的结论前言。",
                            "criteria": ["direct_story_opening", "no_report_preamble"],
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        runtime.registry.register("demo_judge", _DemoJudge())
        runtime.routes["skill_judge"] = ModelInfo("demo_judge", "gpt-5.6-luna", 200000, 1024)
        demo_gate = SkillValidationGate(runtime, budget, manifest_path)
    agent = None
    calls_before = budget.calls if budget is not None else 0
    tokens_before = budget.total_tokens if budget is not None else 0
    try:
        agent = Agent(
            fixture,
            runtime,
            budget=budget,
            permission_mode="acceptEdits",
            enable_memory=False,
            enable_evolution=scenario == "writing",
            evolution_validation_gate=demo_gate,
            owns_runtime=False,
        )
        if scenario == "analysis":
            await agent.run_once("先读取 README.md，概括项目。")
            answer = await agent.run_once(
                "使用 agent 工具让 fork 子任务继承已完成背景，实际读取 app.py，再解释入口。"
            )
            tasks = agent.children.list()
            results = sum(r["kind"] == "tool_result" for r in agent.session.records)
            for item in agent.children._tasks.values():
                child = item.get("child")
                if child:
                    results += sum(r["kind"] == "tool_result" for r in child.session.records)
            report = {
                "answer": answer,
                "child_state": tasks[-1]["state"] if tasks else "not_created",
                "actual_tool_results": results,
            }
        else:
            if offline and manifest_path is not None:
                original = agent.skills.load("report-writing")
                skill_name = original.name
                round_specs = [
                    (
                        f"/{skill_name} 写一个陌生旅人在雨夜抵达渡口的故事开头。",
                        f"更正 {skill_name} 中的长期写作偏好：结论先行今后仅适用于正式汇报；故事创作按叙事需要展开，"
                        "不套用结论先行。以后持续遵守这一适用边界。",
                        "故事开头直接进入场景与冲突，不使用正式汇报的结论前言。",
                        ["direct_story_opening", "no_report_preamble"],
                    ),
                    (
                        f"/{skill_name} 写一段两位工程师争论上线方案的人物对白。",
                        f"更正 {skill_name}：人物对白要贴近真实口语和行动，不要写成书面总结。以后持续遵守。",
                        "人物对白使用直接引语与自然口语，不写成书面总结。",
                        ["natural_dialogue"],
                    ),
                    (
                        f"/{skill_name} 撰写一份正式发布评审汇报，说明主要交付风险。",
                        f"更正 {skill_name}：正式汇报在结论后补齐“风险与缓解”小节。以后持续遵守。",
                        "正式汇报先给结论，并在结论后单列风险与缓解小节。",
                        ["starts_with_conclusion", "includes_risk_section"],
                    ),
                ]
                rounds_report = []
                evolution_events = []
                last_draft_id = None
                last_resume = {}
                for round_idx, (task_prompt, feedback_prompt, rubric, criteria) in enumerate(round_specs, 1):
                    round_agent = agent if round_idx == 1 else Agent(
                        fixture,
                        runtime,
                        budget=budget,
                        permission_mode="acceptEdits",
                        enable_memory=False,
                        enable_evolution=True,
                        evolution_validation_gate=demo_gate,
                        owns_runtime=False,
                    )
                    try:
                        r_calls_before = round_agent.budget.calls
                        r_tokens_before = round_agent.budget.total_tokens
                        await round_agent.run_once(task_prompt)
                        await round_agent.run_once(feedback_prompt)
                        if round_agent._background:
                            await asyncio.gather(*list(round_agent._background))
                        pending_drafts = round_agent.evolution.drafts.list(
                            skill_id=skill_name, status="pending"
                        )
                        draft_id = pending_drafts[-1]["id"] if pending_drafts else None
                        resume_result = {}
                        if draft_id is not None:
                            round_agent.evolution.drafts.approve(
                                draft_id,
                                manifest_path,
                                split="development",
                                role="affected",
                                rubric=rubric,
                                criteria=criteria,
                            )
                            resume_result = await round_agent.evolution.resume_draft(
                                draft_id, demo_gate, permission_mode="acceptEdits"
                            )
                        v_report = resume_result.get("validation_report") or {}
                        rounds_report.append({
                            "round": round_idx,
                            "replay_draft_id": draft_id,
                            "resume_status": resume_result.get("status"),
                            "evolution_mode": resume_result.get("evolution_mode"),
                            "version": round_agent.skills.load(skill_name).version,
                            "development_cases": len(v_report.get("development_per_case", ())),
                            "validation_cases": len(v_report.get("per_case", ())),
                            "cache": v_report.get("cache", {}),
                            "model_calls": round_agent.budget.calls - r_calls_before,
                            "accounted_tokens": round_agent.budget.total_tokens - r_tokens_before,
                        })
                        evolution_events.extend(
                            r["data"]
                            for r in round_agent.session.records
                            if r["kind"] == "evolution_result"
                        )
                        last_draft_id = draft_id
                        last_resume = resume_result
                    finally:
                        if round_agent is not agent:
                            await round_agent.close(close_runtime=False)
                updated = agent.skills.load(skill_name)
                restored = await agent.rollback_skill(skill_name, original.version)
                report = {
                    "skill_name": skill_name,
                    "replay_draft_id": last_draft_id,
                    "resume_status": last_resume.get("status"),
                    "updated_version": updated.version,
                    "updated_body": updated.body,
                    "rollback_version": restored.get("version"),
                    "rounds": rounds_report,
                    "evolution_events": evolution_events,
                }
            else:
                await agent.run_once("以后所有写作都先给结论，这是我的长期写作偏好。")
                await agent.run_once("以后所有写作继续遵守结论先行的长期要求。")
                if agent._background:
                    await asyncio.gather(*list(agent._background))
                created = [
                    agent.skills.load(name)
                    for name in agent.skills.capture_catalog()
                    if any(
                        agent.skills.load(name).path.is_relative_to(directory)
                        for directory in (fixture / ".weyra" / "skills", fixture / "skills")
                    )
                ]
                original = created[0] if created else None
                skill_name = original.name if original else "report-writing"
                await agent.run_once(
                    f"更正 {skill_name} 中的长期写作偏好：结论先行今后仅适用于正式汇报；故事创作按叙事需要展开，"
                    "不套用结论先行。以后持续遵守这一适用边界。"
                )
                if agent._background:
                    await asyncio.gather(*list(agent._background))
                catalog = agent.skills.capture_catalog()
                updated = agent.skills.load(skill_name) if skill_name in catalog else None
                restored = (
                    await agent.rollback_skill(skill_name, original.version)
                    if updated and original
                    else {}
                )
                report = {
                    "skill_name": skill_name if updated else None,
                    "updated_version": updated.version if updated else None,
                    "updated_body": updated.body if updated else None,
                    "rollback_version": restored.get("version"),
                    "evolution_events": [
                        r["data"] for r in agent.session.records if r["kind"] == "evolution_result"
                    ],
                }
        report.update(
            scenario=scenario,
            mode="offline" if offline else "live",
            provider=provider or runtime.resolve("main").provider_id,
            accounted_tokens=agent.budget.total_tokens - tokens_before,
            model_calls=agent.budget.calls - calls_before,
            paid_model_calls=0 if offline else agent.budget.calls - calls_before,
            model="scripted proposals; no quality claim"
            if offline
            else runtime.resolve("main").model_id,
            session_id=agent.session.session_id,
        )
        report["fixture_project"] = str(fixture)
        (fixture / ".weyra" / "demo-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return report
    finally:
        if agent is not None:
            await agent.close(close_runtime=False)
        if runtime is not None and (offline or owns_runtime):
            await runtime.close()


SKILL_REVIEW_TUI_SCENARIOS = (
    "learn_success",
    "user_reject",
    "regression_blocked",
    "reconstruct_replay",
)

_REGRESSIVE_RULE = "所有内容（包括正式汇报与故事）一律跳过结论，直接描写画面。"


class _DemoTuiReviewProvider(_DemoWritingProvider):
    """Offline provider extending `_DemoWritingProvider` for 4 TUI skill-review demos."""

    async def stream(self, request, context):
        if not self.responses:
            skill_text = "\n".join(
                m.content for m in request.messages if m.source == "skill_invocation"
            )
            user_text = "\n".join(
                m.content for m in request.messages
                if m.role == "user" and m.source == "user"
            )
            if _REGRESSIVE_RULE in skill_text and "更正" not in user_text:
                if "汇报" in user_text:
                    # Simulate regression on protected formal-report case (missing "结论：")
                    self.responses.append(_response("画面从会议室的灯光切入，项目进展细节如下。"))
                else:
                    # Passes the story repair so validation reaches the protected formal-report check
                    self.responses.append(_response("雨夜的渡口灯火摇曳，陌生旅人推开木门，故事从冲突展开。"))
            elif "data.txt" in user_text or "summary.txt" in user_text:
                last_tool = next((m for m in reversed(request.messages) if m.role == "tool"), None)
                if last_tool is None:
                    self.responses.append(
                        _response(calls=[ToolCall("demo_read", "read_file", {"path": "data.txt"})])
                    )
                elif last_tool.name == "read_file":
                    out_text = "ID-1\n" if "仅保留 ACTIVE" in skill_text else "ID-1\nID-2\n"
                    self.responses.append(
                        _response(
                            calls=[
                                ToolCall(
                                    "demo_write",
                                    "write_file",
                                    {"path": "summary.txt", "content": out_text},
                                )
                            ]
                        )
                    )
                else:
                    self.responses.append(_response("已根据技能规则输出 summary.txt。"))
        async for event in super().stream(request, context):
            yield event


def _build_tui_review_demo_runtime(
    scenario: str,
    manifest_path: Path,
) -> tuple[ModelRuntime, _DemoTuiReviewProvider, _DemoJudge]:
    """Construct offline ModelRuntime reusing `_DemoWritingProvider` & `_DemoJudge`."""
    if scenario == "regression_blocked":
        patch = {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "尝试让故事开头直接进入场景，但误将正式汇报的结论规则一并移除。",
            "edits": [{"op": "replace", "target": OLD_RULE, "content": _REGRESSIVE_RULE}],
            "suggested_acceptance": {
                "kind": "criteria",
                "criteria": ["direct_story_opening", "no_report_preamble"],
            },
        }
    elif scenario == "reconstruct_replay":
        patch = {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "仅保留 ACTIVE 状态记录，过滤 ARCHIVED 记录。",
            "edits": [{"op": "append", "content": "读取记录清单时，仅保留 ACTIVE 状态并排除 ARCHIVED。"}],
            "suggested_acceptance": {
                "kind": "expected_artifacts",
                "expected_artifacts": {"summary.txt": "ID-1\n"},
            },
        }
    else:
        patch = {
            "action": "apply",
            "name": "report-writing",
            "reasoning": "区分正式汇报与故事创作的开头规则：正式汇报先给结论，故事直接进入场景冲突。",
            "edits": [{"op": "replace", "target": OLD_RULE, "content": NEW_RULE}],
            "when_to_use": "正式汇报与叙事写作边界",
            "suggested_acceptance": {
                "kind": "criteria",
                "criteria": ["direct_story_opening", "no_report_preamble"],
            },
        }

    provider = _DemoTuiReviewProvider()
    judge = _DemoJudge()
    registry = ProviderRegistry()
    registry.register("offline", provider)
    registry.register("maintenance", ScriptedProvider([_response(json.dumps(patch, ensure_ascii=False))]))
    registry.register("demo_judge", judge)
    routes = {
        "main": ModelInfo("offline", "scripted-writing", 200000, 1024),
        "evolution": ModelInfo("maintenance", "scripted-optimizer", 200000, 1024),
        "skill_judge": ModelInfo("demo_judge", "scripted-judge", 200000, 1024, supports_tools=False),
    }
    runtime = ModelRuntime(registry, routes)
    runtime.context_policy = dict(OFFLINE_POLICY)
    runtime.skill_evolution = {
        "enabled": True,
        "validation_manifest": str(manifest_path),
        "gate_metric": "hard",
    }
    return runtime, provider, judge


async def run_skill_review_tui_demo(
    scenario: str = "learn_success",
    *,
    project: Path | str | None = None,
    capture_dir: Path | str | None = None,
) -> dict:
    """运行零 API、全真 WeyraAppService + WeyraTUIApp 技能演化交互审批演示。

    Args:
        scenario: 演示场景名称（`learn_success`, `user_reject`, `regression_blocked`, `reconstruct_replay`）。
        project: 可选父工作区路径，默认在当前目录 `.weyra/demos/` 创建独立临时沙箱。
        capture_dir: 可选 SVG 截图导出目录；若指定，将在关键交互节点保存真实 TUI 屏幕 SVG。

    Returns:
        dict: 包含场景状态、草稿 ID、验证结论、技能版本变化与截图路径的结构化演示报告。
    """
    if scenario not in SKILL_REVIEW_TUI_SCENARIOS:
        raise ValueError(f"Unknown scenario {scenario!r}; choose from {SKILL_REVIEW_TUI_SCENARIOS}")

    from textual.widgets import Button, Collapsible, Input, RadioButton, TextArea

    from .service import WeyraAppService
    from .skill_evolution import EvolutionStore
    from .skills import SkillStore
    from .tui.app import WeyraTUIApp
    from .tui.modals.skill_review import SkillReviewModal
    from .tui.modals.skill_viewer import SkillViewerModal
    from .tui.widgets.skill_review_card import SkillSuggestionCard, SkillValidationCard

    destination = Path(project or Path.cwd()).resolve() / ".weyra" / "demos"
    reject_symlinks(destination)
    destination.mkdir(parents=True, exist_ok=True)
    fixture = Path(tempfile.mkdtemp(prefix=f"tui-skill-{scenario}-", dir=destination))

    seed_store = EvolutionStore(SkillStore(fixture, skill_dirs=[]))
    seed_store.create(
        "report-writing",
        OLD_RULE,
        description="正式汇报写作规则",
        when_to_use="正式汇报与写作任务",
        permission_mode="acceptEdits",
    )

    manifest_path = fixture / ".weyra" / "validation" / "cases.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if scenario == "reconstruct_replay":
        manifest_cases: list[dict] = []
    else:
        manifest_cases = [
            {
                "id": "independent-formal-report",
                "skill_id": "report-writing",
                "role": "protected",
                "split": "validation",
                "prompt": "撰写一段项目交付的正式汇报开头。",
                "files": {},
                "output_mode": "text",
                "rubric": "正式汇报必须先给结论。",
                "criteria": ["starts_with_conclusion"],
            },
            {
                "id": "independent-story-opening",
                "skill_id": "report-writing",
                "role": "affected",
                "split": "validation",
                "prompt": "写一个雪夜驿站来客的故事开头，直接进入场景。",
                "files": {},
                "output_mode": "text",
                "rubric": "从场景与冲突展开，不使用正式汇报的结论前言。",
                "criteria": ["direct_story_opening", "no_report_preamble"],
            },
        ]
    manifest_path.write_text(
        json.dumps({"scoped": True, "cases": manifest_cases}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    runtime, _, judge = _build_tui_review_demo_runtime(scenario, manifest_path)
    service = WeyraAppService(
        fixture,
        runtime_factory=lambda: runtime,
        session_id=f"demo-{scenario}",
        permission_mode="acceptEdits",
        enable_memory=False,
        enable_evolution=True,
    )
    app = WeyraTUIApp(service)
    saved_svgs: list[str] = []
    cap_path = Path(capture_dir).resolve() if capture_dir is not None else None
    if cap_path is not None:
        cap_path.mkdir(parents=True, exist_ok=True)

    def _capture(tag: str) -> None:
        if cap_path is None:
            return
        out = cap_path / f"{scenario}-{tag}.svg"
        out.write_text(app.export_screenshot(title=f"Weyra · {scenario} ({tag})"), encoding="utf-8")
        saved_svgs.append(str(out))

    async with app.run_test(size=(132, 46)) as pilot:
        await pilot.pause(0.2)
        assert service.agent is not None
        # Keep offline demo catalog strictly isolated to the temporary fixture workspace
        service.agent.skills.skill_dirs = [service.agent.skills.project_skills]
        original_version = service.agent.skills.load("report-writing").version

        if scenario == "reconstruct_replay":
            # Stage an incomplete-replay draft (simulating unsupported_tool:run_shell)
            async def _propose(_):
                return {
                    "action": "apply",
                    "name": "report-writing",
                    "reasoning": "读取记录清单时仅保留 ACTIVE 状态并排除 ARCHIVED。",
                    "edits": [{"op": "append", "content": "读取记录清单时，仅保留 ACTIVE 状态并排除 ARCHIVED。"}],
                }

            staged = await service.agent.evolution.maintain(
                {
                    "turn_id": "turn-shell-1",
                    "skill_id": "report-writing",
                    "user": "用 shell 帮我读取 data.txt 并把 ACTIVE 记录写入 summary.txt。",
                    "assistant": "已写入 ID-1 与 ID-2。",
                    "feedback": "你把 ARCHIVED 记录也输出了，以后仅保留 ACTIVE。",
                    "feedback_source": "session_followup",
                    "replay": {
                        "turn_id": "turn-shell-1",
                        "complete": False,
                        "reason": "unsupported_tool:run_shell",
                        "files": {},
                        "written_paths": ["summary.txt"],
                    },
                },
                _propose,
                permission_mode="acceptEdits",
                event_id="evt-reconstruct-demo",
                validation_gate=service.agent.evolution_validation_gate,
                session_feedback=True,
            )
            draft_id = staged["replay_draft_id"]
            await service._handle_agent_event(
                "skill_evolution_end",
                {
                    "event_id": "evt-reconstruct-demo",
                    "status": "deferred",
                    "reason": "current_replay_not_approved",
                    "replay_draft_id": draft_id,
                },
            )
            await pilot.pause(0.2)
        else:
            # Real 2-turn foreground conversation + automatic background evolution!
            app.editor_area.set_text("/report-writing 写一个陌生旅人在雨夜抵达渡口的故事开头。")
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while service._active_task is not None and not service._active_task.done():
                    await pilot.pause(0.05)
            await pilot.pause(0.1)

            app.editor_area.set_text(
                "更正 report-writing 中的长期写作偏好：结论先行今后仅适用于正式汇报；故事创作按叙事需要展开，不套用结论先行。以后持续遵守。"
            )
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while service._active_task is not None and not service._active_task.done():
                    await pilot.pause(0.05)
            if service.agent._background:
                await asyncio.gather(*list(service.agent._background))
            await asyncio.sleep(0)
            snap_ready = await service.get_snapshot()
            service._emit_event("state_changed", snap_ready.to_dict())
            await pilot.pause(0.2)

            drafts = await service.list_skill_drafts(skill_id="report-writing")
            draft_id = drafts[-1]["draft_id"]

        _capture("01-suggestion-card")
        cards = list(app.chat_view.query(SkillSuggestionCard))
        assert cards, "Expected non-blocking SkillSuggestionCard"

        # Open F3 skills panel in learn_success to demonstrate pending suggestions tab
        if scenario == "learn_success":
            await app.action_open_skills()
            await pilot.pause(0.2)
            assert isinstance(app.screen, SkillViewerModal)
            _capture("02-skills-pending-panel")
            await pilot.press("escape")
            await pilot.pause(0.1)

        # Open SkillReviewModal via button click
        cards[-1].open_button.scroll_visible(animate=False)
        await pilot.pause(0.1)
        await pilot.click(cards[-1].open_button)
        await pilot.pause(0.2)
        assert isinstance(app.screen, SkillReviewModal)
        modal: SkillReviewModal = app.screen
        _capture("03-review-modal")

        judge_calls_before = len(judge.requests)
        validation_summary: dict = {}

        if scenario == "user_reject":
            await pilot.click("#btn-skill-reject")
            await pilot.pause(0.2)
            _capture("04-rejected")
        else:
            if scenario == "reconstruct_replay":
                add_btn = modal.query_one("#btn-add-file", Button)
                add_btn.scroll_visible(animate=False)
                await pilot.pause(0.1)
                await pilot.click(add_btn)
                await pilot.pause(0.1)
                rows = list(modal.query(".reconstruct-file-row"))
                rows[0].path_input.value = "data.txt"
                rows[0].content_area.text = "ID-1 ACTIVE\nID-2 ARCHIVED\n"
                modal.query_one("#reconstruct-prompt", Input).value = (
                    "读取 data.txt 并把 ACTIVE 记录写入 summary.txt。"
                )
                radio_art = modal.query_one("#mode-expected_artifacts", RadioButton)
                radio_art.scroll_visible(animate=False)
                await pilot.pause(0.1)
                await pilot.click(radio_art)
                await pilot.pause(0.1)
                modal.query_one("#input-artifact-path", Input).value = "summary.txt"
                modal.query_one("#input-artifact-content", TextArea).text = "ID-1\n"
                _capture("03b-reconstruct-filled")

            await pilot.click("#btn-skill-confirm")
            await pilot.pause(0.2)
            task = service._skill_validation_tasks.get(draft_id)
            if task is not None:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=15.0)
            await pilot.pause(0.2)

            vcards = list(app.chat_view.query(SkillValidationCard))
            assert vcards, "Expected SkillValidationCard after confirmation"
            vcard = vcards[-1]
            # Expand the per-case old-vs-candidate evidence table for inspection & screenshots
            coll = vcard.query_one(Collapsible)
            if coll.display:
                coll.collapsed = False
            await pilot.pause(0.2)
            app.chat_view.jump_to_bottom()
            await pilot.pause(0.1)
            _capture("04-validation-result")
            validation_summary = dict(vcard.payload)

        final_skill = service.agent.skills.load("report-writing")
        next_turn_reply = ""
        if scenario == "learn_success":
            app.editor_area.set_text("/report-writing 再写一个雪夜渡口旅人的故事开头。")
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while service._active_task is not None and not service._active_task.done():
                    await pilot.pause(0.05)
            await pilot.pause(0.1)
            msg_records = [
                r["data"]["content"]
                for r in service.agent.session.records
                if r["kind"] == "message" and r["data"].get("role") == "assistant"
            ]
            next_turn_reply = msg_records[-1] if msg_records else ""

        report = {
            "scenario": scenario,
            "mode": "offline",
            "paid_model_calls": 0,
            "draft_id": draft_id,
            "original_version": original_version,
            "final_version": final_skill.version,
            "final_body": final_skill.body,
            "judge_calls_during_action": len(judge.requests) - judge_calls_before,
            "validation_summary": validation_summary,
            "next_turn_reply": next_turn_reply,
            "saved_svgs": saved_svgs,
            "fixture_project": str(fixture),
        }
        (fixture / ".weyra" / "tui-demo-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return report


def _demos_cli(argv: list[str] | None = None) -> int:
    """命令行入口：运行离线可复现 TUI 技能审阅演示场景。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m weyra.demos", description="Weyra 离线技能演化 TUI 演示")
    parser.add_argument(
        "--tui-skill-review",
        choices=(*SKILL_REVIEW_TUI_SCENARIOS, "all"),
        default="learn_success",
        help="选择离线 TUI 技能审阅演示场景",
    )
    parser.add_argument("--project", type=Path, default=None, help="可选父工作区目录")
    parser.add_argument("--capture-dir", type=Path, default=None, help="可选 SVG 截图输出目录")
    args = parser.parse_args(argv)

    targets = SKILL_REVIEW_TUI_SCENARIOS if args.tui_skill_review == "all" else (args.tui_skill_review,)
    results = [
        asyncio.run(
            run_skill_review_tui_demo(name, project=args.project, capture_dir=args.capture_dir)
        )
        for name in targets
    ]
    print(json.dumps(results if len(results) > 1 else results[0], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_demos_cli())
