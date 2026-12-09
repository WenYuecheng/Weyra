"""Zero-API Stage 3 end-to-end tests for Weyra Skill Review TUI demos & recovery.

Covers:
  - All 4 offline TUI demos (learn_success, user_reject, regression_blocked, reconstruct_replay)
    running end-to-end through real WeyraAppService + WeyraTUIApp Textual Pilot
  - Continuous 3-round maintenance accumulation through Service + TUI
  - Process-restart recovery banner in WeyraTUIApp (never fakes running) + lost publish event recovery
"""

from __future__ import annotations

import asyncio
import json

from weyra.contracts import ModelInfo, ModelResponse, Usage
from weyra.demos import (
    DIALOGUE_RULE,
    NEW_RULE,
    OLD_RULE,
    RISK_RULE,
    _DemoJudge,
    _DemoWritingProvider,
    run_skill_review_tui_demo,
)
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.service import WeyraAppService
from weyra.skill_evolution import EvolutionStore
from weyra.skill_replay import init_manifest
from weyra.skills import SkillStore
from weyra.tui.app import WeyraTUIApp
from weyra.tui.widgets.message import SystemNoticeWidget
from weyra.tui.widgets.skill_review_card import SkillValidationCard


def test_e2e_demo_learn_success(tmp_path):
    report = asyncio.run(run_skill_review_tui_demo("learn_success", project=tmp_path))
    assert report["paid_model_calls"] == 0
    assert report["original_version"] == "1.0.0"
    assert report["final_version"] == "1.0.1"
    assert NEW_RULE in report["final_body"]
    vs = report["validation_summary"]
    assert vs["status"] == "updated"
    assert vs["current_repair_passed"] is True
    assert vs["has_validation_cases"] is True
    assert vs["validation_count"] == 2
    assert len(vs["case_rows"]) == 3  # 1 current repair + 2 independent validation
    # Next turn automatically adopts the newly published skill (story opening without "结论：")
    assert report["next_turn_reply"]
    assert not report["next_turn_reply"].startswith("结论：")


def test_e2e_demo_user_reject(tmp_path):
    report = asyncio.run(run_skill_review_tui_demo("user_reject", project=tmp_path))
    assert report["paid_model_calls"] == 0
    assert report["original_version"] == "1.0.0"
    assert report["final_version"] == "1.0.0"
    assert report["final_body"].strip() == OLD_RULE
    assert report["judge_calls_during_action"] == 0


def test_e2e_demo_regression_blocked(tmp_path):
    report = asyncio.run(run_skill_review_tui_demo("regression_blocked", project=tmp_path))
    assert report["paid_model_calls"] == 0
    assert report["original_version"] == "1.0.0"
    assert report["final_version"] == "1.0.0"
    assert report["final_body"].strip() == OLD_RULE
    vs = report["validation_summary"]
    assert vs["status"] == "rejected"
    assert vs["reason"] == "protected_regression"
    assert "受保护" in vs["user_message"]
    # Per-case table shows the protected formal-report regression explicitly
    prot = [row for row in vs["case_rows"] if row["category"] == "独立保护"]
    assert len(prot) == 1
    assert prot[0]["old_passed"] is True
    assert prot[0]["candidate_passed"] is False


def test_e2e_demo_reconstruct_replay(tmp_path):
    report = asyncio.run(run_skill_review_tui_demo("reconstruct_replay", project=tmp_path))
    assert report["paid_model_calls"] == 0
    assert report["original_version"] == "1.0.0"
    assert report["final_version"] == "1.0.1"
    assert "仅保留 ACTIVE" in report["final_body"]
    vs = report["validation_summary"]
    assert vs["status"] == "updated"
    assert vs["has_validation_cases"] is False
    assert vs["validation_summary_text"] == "无独立验证题"


def test_e2e_three_round_continuous_evolution_and_restart_recovery(tmp_path):
    async def _run():
        project = tmp_path / "three_rounds"
        project.mkdir()
        seed = EvolutionStore(SkillStore(project, skill_dirs=[]))
        seed.create("report-writing", OLD_RULE, description="写作规则", permission_mode="acceptEdits")
        manifest = init_manifest(project, project / ".weyra" / "validation" / "cases.json")

        patches = [
            {
                "action": "apply",
                "name": "report-writing",
                "reasoning": "区分正式汇报与故事开头",
                "edits": [{"op": "replace", "target": OLD_RULE, "content": NEW_RULE}],
            },
            {
                "action": "apply",
                "name": "report-writing",
                "reasoning": "补充自然人物对白要求",
                "edits": [{"op": "append", "content": DIALOGUE_RULE}],
            },
            {
                "action": "apply",
                "name": "report-writing",
                "reasoning": "正式汇报补充风险与缓解小节",
                "edits": [{"op": "append", "content": RISK_RULE}],
            },
        ]

        def _make_rt(patch_list):
            reg = ProviderRegistry()
            reg.register("offline", _DemoWritingProvider())
            reg.register(
                "maintenance",
                ScriptedProvider([ModelResponse(json.dumps(p, ensure_ascii=False), usage=Usage(10, 5)) for p in patch_list]),
            )
            reg.register("judge", _DemoJudge())
            rt = ModelRuntime(
                reg,
                {
                    "main": ModelInfo("offline", "scripted", 200000, 1024),
                    "evolution": ModelInfo("maintenance", "scripted", 200000, 1024),
                    "skill_judge": ModelInfo("judge", "scripted", 200000, 1024, supports_tools=False),
                },
            )
            rt.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
            rt.skill_evolution = {"enabled": True, "validation_manifest": str(manifest), "gate_metric": "hard"}
            return rt

        rounds = [
            (
                "/report-writing 写一个雨夜渡口旅人的故事开头。",
                "更正 report-writing：故事不套用结论先行。",
                ["direct_story_opening", "no_report_preamble"],
            ),
            (
                "/report-writing 写一段两位工程师讨论上线的人物对白。",
                "更正 report-writing：人物对白贴近自然口语。",
                ["natural_dialogue"],
            ),
            (
                "/report-writing 撰写一份正式发布评审汇报，说明主要交付风险。",
                "更正 report-writing：正式汇报增加风险与缓解小节。",
                ["starts_with_conclusion", "includes_risk_section"],
            ),
        ]

        service = WeyraAppService(
            project,
            runtime_factory=lambda: _make_rt(patches),
            permission_mode="acceptEdits",
            enable_memory=False,
            enable_evolution=True,
        )
        await service.start()
        try:
            for idx, (task_text, fb_text, criteria) in enumerate(rounds, 1):
                if idx > 1:
                    await service.new_session()
                await service.submit(task_text, client_request_id=f"r{idx}-t")
                await asyncio.wait_for(service._active_task, timeout=5.0)
                await service.submit(fb_text, client_request_id=f"r{idx}-fb")
                await asyncio.wait_for(service._active_task, timeout=5.0)
                if service.agent._background:
                    await asyncio.gather(*list(service.agent._background))
                drafts = [d for d in await service.list_skill_drafts(skill_id="report-writing") if d["stage"] == "pending"]
                assert len(drafts) == 1
                did = drafts[0]["draft_id"]

                # On round 3, approve without resuming to test TUI process-restart recovery!
                if idx == 3:
                    ok = await service.approve_skill_draft(
                        did,
                        acceptance_mode="criteria",
                        criteria=criteria,
                        auto_resume=False,
                    )
                    assert ok.ok is True
                    round3_draft_id = did
                    break

                res = await service.approve_skill_draft(
                    did,
                    acceptance_mode="criteria",
                    criteria=criteria,
                    auto_resume=True,
                )
                assert res.ok is True
                task = service._skill_validation_tasks.get(did)
                if task is not None:
                    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=15.0)
                assert service._skill_validation_states[did]["outcome_status"] == "updated"
                assert service.agent.skills.load("report-writing").version == f"1.0.{idx}"
        finally:
            await service.close()

        # Simulate process restart with brand new Service + WeyraTUIApp:
        # must show recovery notice, NEVER fake running, and allow resuming to 1.0.3!
        service2 = WeyraAppService(
            project,
            runtime_factory=lambda: _make_rt([]),
            permission_mode="acceptEdits",
            enable_memory=False,
            enable_evolution=True,
        )
        app2 = WeyraTUIApp(service2)
        async with app2.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            assert app2.ui_state.skill_validation_running is False
            assert app2.ui_state.pending_skill_count == 1
            notices = [str(n.render()) for n in app2.chat_view.query(SystemNoticeWidget)]
            assert any("上次技能验证未完成" in text for text in notices)

            await app2._resume_skill_draft(round3_draft_id)
            task = service2._skill_validation_tasks.get(round3_draft_id)
            if task is not None:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=15.0)
            await pilot.pause(0.2)
            assert service2.agent.skills.load("report-writing").version == "1.0.3"
            vcards = list(app2.chat_view.query(SkillValidationCard))
            assert len(vcards) == 1
            assert vcards[0].payload["status"] == "updated"
            # Round 3 verified all 3 accumulated development cases (1 current repair + 2 historical regressions)
            assert vcards[0].payload["history_regression_count"] == 2
            assert vcards[0].payload["history_regression_passed"] == 2

    asyncio.run(_run())
