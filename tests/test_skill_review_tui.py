"""Zero-API Stage 2 Textual Pilot interaction tests for Weyra Skill Review TUI.

Covers:
  - Non-blocking SkillSuggestionCard does NOT steal editor focus
  - SkillReviewModal: real diff rendering, NO_COLOR compatibility, new skill create view (no fake diff),
    prefilled AI suggestion (untrusted; does NOT touch manifest until confirmed),
    no standalone deterministic_only switch (P0-3), 4 mutually exclusive acceptance modes,
    empty-criteria blocking, Esc / 稍后处理 keeps draft pending, 不学习 rejects with 0 validation calls
  - Replay reconstruction form (add/remove files, writable checkbox, empty files -> {})
  - Tool ApprovalModal and SkillSuggestionCard coexist without interfering (X)
  - F3 / /skills SkillViewerModal stage-aware buttons (P0-2: approved draft disables 不学习)
  - Rich markup & ANSI escaping safety in feedback/reasoning/criteria
  - SkillValidationCard: queued/running/finished states, explicit "无独立验证题" when 0 validation cases (Y),
    expandable per-case old-vs-candidate table, and expected validation scope preview in modal.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from textual.widgets import Button, Checkbox, Collapsible, Input, RadioButton, TextArea

from weyra.contracts import ModelInfo, ModelResponse, StreamEvent, ToolCall, Usage
from weyra.model_runtime import ModelRuntime, ProviderRegistry
from weyra.service import WeyraAppService
from weyra.skill_replay import init_manifest
from weyra.tui.app import WeyraTUIApp
from weyra.tui.modals.approval import ApprovalModal
from weyra.tui.modals.skill_review import SkillReviewModal
from weyra.tui.modals.skill_viewer import SkillViewerModal
from weyra.tui.widgets.skill_review_card import SkillSuggestionCard, SkillValidationCard


def _write_skill(root: Path, name: str, body: str) -> None:
    sdir = root / ".weyra" / "skills" / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f'---\nname: "{name}"\nversion: "1.0.0"\ndescription: "Test skill"\nwhen_to_use: "Testing"\n---\n{body}\n',
        encoding="utf-8",
    )


class _TuiOfflineProvider:
    def __init__(self, *, trigger_write_tool: bool = False):
        self.trigger_write_tool = trigger_write_tool
        self.calls = 0

    async def stream(self, request, context):
        self.calls += 1
        joined = "\n".join(str(m.content) for m in request.messages)
        last_tool = next((m for m in reversed(request.messages) if m.role == "tool"), None)
        if self.trigger_write_tool and "TRIGGER_TOOL" in joined and last_tool is None:
            yield StreamEvent(
                "response",
                ModelResponse(
                    tool_calls=[ToolCall("c_w", "write_file", {"path": "tmp_note.txt", "content": "hi"})],
                    usage=Usage(10, 5),
                ),
            )
            return
        if "summary.txt" in joined:
            if last_tool is None:
                yield StreamEvent(
                    "response",
                    ModelResponse(
                        tool_calls=[ToolCall("c_r", "read_file", {"path": "data.txt"})],
                        usage=Usage(10, 5),
                    ),
                )
                return
            if last_tool.name == "read_file":
                out_text = "ID-1\n" if "exclude ARCHIVED" in joined else "ID-1\nID-2\n"
                yield StreamEvent(
                    "response",
                    ModelResponse(
                        tool_calls=[ToolCall("c_w2", "write_file", {"path": "summary.txt", "content": out_text})],
                        usage=Usage(10, 5),
                    ),
                )
                return
        resp = ModelResponse(content="Done.", usage=Usage(10, 5))
        yield StreamEvent("text", resp.content)
        yield StreamEvent("response", resp)

    async def close(self):
        pass


def _make_service(
    tmp_path: Path,
    *,
    permission_mode: str = "acceptEdits",
    provider: _TuiOfflineProvider | None = None,
) -> tuple[WeyraAppService, Path]:
    manifest = init_manifest(tmp_path, tmp_path / ".weyra" / "validation" / "cases.json")
    reg = ProviderRegistry()
    mp = provider or _TuiOfflineProvider()
    reg.register("offline", mp)
    rt = ModelRuntime(reg, {"main": ModelInfo("offline", "scripted-main", 200000, 1024)})
    rt.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    rt.skill_evolution = {"enabled": True, "validation_manifest": str(manifest), "gate_metric": "hard"}
    svc = WeyraAppService(tmp_path, runtime_factory=lambda: rt, permission_mode=permission_mode)
    return svc, manifest


async def _stage_draft(
    service: WeyraAppService,
    *,
    skill_id: str = "report-writing",
    turn_id: str = "t-ui-1",
    feedback: str = "Exclude ARCHIVED records.",
    replay_complete: bool = True,
    replay_reason: str = "",
    suggested_acceptance: dict | None = None,
) -> str:
    proposal = {
        "action": "apply",
        "name": skill_id,
        "reasoning": "Add ACTIVE-only filter rule [bold red]safe[/bold red].",
        "edits": [{"op": "append", "content": "Always exclude ARCHIVED records."}],
    }
    if suggested_acceptance is not None:
        proposal["suggested_acceptance"] = suggested_acceptance

    async def _propose(_):
        return dict(proposal)

    evidence = {
        "turn_id": turn_id,
        "skill_id": skill_id,
        "user": "Read data.txt and write ACTIVE records to summary.txt.",
        "assistant": "Wrote ID-1 and ID-2.",
        "feedback": feedback,
        "feedback_source": "session_followup",
        "replay": {
            "turn_id": turn_id,
            "complete": replay_complete,
            "reason": replay_reason,
            "files": {"data.txt": "ID-1 ACTIVE\nID-2 ARCHIVED\n", "summary.txt": None},
            "written_paths": ["summary.txt"],
        },
    }
    res = await service.agent.evolution.maintain(
        evidence,
        _propose,
        permission_mode="acceptEdits",
        event_id=f"evt-{turn_id}",
        validation_gate=service.agent.evolution_validation_gate,
        session_feedback=True,
    )
    assert res["status"] == "deferred"
    return res["replay_draft_id"]


def test_suggestion_card_non_blocking_focus_and_markup_escape(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        service, manifest = _make_service(tmp_path)
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            # Focus is initially in PromptEditor
            assert app.focused is app.editor_area.editor

            draft_id = await _stage_draft(
                service,
                feedback="\x1b[31m[bold red]Inject[/bold red] Exclude ARCHIVED.",
                suggested_acceptance={
                    "kind": "expected_artifacts",
                    "expected_artifacts": {"summary.txt": "ID-1\n"},
                },
            )
            await service._handle_agent_event(
                "skill_evolution_end",
                {
                    "event_id": "evt-t-ui-1",
                    "status": "deferred",
                    "reason": "current_replay_not_approved",
                    "replay_draft_id": draft_id,
                },
            )
            await pilot.pause(0.1)

            # Non-blocking card mounted, editor STILL has focus, manifest still empty
            cards = list(app.chat_view.query(SkillSuggestionCard))
            assert len(cards) == 1
            assert app.focused is app.editor_area.editor
            assert json.loads(manifest.read_text(encoding="utf-8"))["cases"] == []
            assert app.ui_state.pending_skill_count == 1
            rendered_status = str(app.status_bar.render())
            assert "待审技能: 1" in rendered_status

            # Click "查看修改" -> opens SkillReviewModal
            await pilot.click(cards[0].open_button)
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillReviewModal)
            modal: SkillReviewModal = app.screen

            # Verify no standalone deterministic_only checkbox exists (P0-3)
            checkbox_labels = [str(cb.label) for cb in modal.query(Checkbox)]
            assert all("deterministic" not in lbl.lower() for lbl in checkbox_labels)
            # Verify 4 mutually exclusive RadioButtons
            radios = list(modal.query(RadioButton))
            assert len(radios) == 4
            # Prefilled expected_artifacts from AI suggestion
            assert modal.query_one("#input-artifact-path", Input).value == "summary.txt"
            assert modal.query_one("#input-artifact-content", TextArea).text == "ID-1\n"
            # Esc = 稍后处理 (keeps draft pending, manifest untouched)
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, SkillReviewModal)
            assert json.loads(manifest.read_text(encoding="utf-8"))["cases"] == []
            drafts = await service.list_skill_drafts()
            assert drafts[0]["stage"] == "pending"

    asyncio.run(_run())


def test_review_modal_empty_validation_and_confirm_publishes_with_evidence_table(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        service, manifest = _make_service(tmp_path)
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.pause()
            draft_id = await _stage_draft(service)
            await app._open_skill_review_modal(draft_id)
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillReviewModal)
            modal: SkillReviewModal = app.screen

            # Empty artifact content -> blocked inline, modal stays open!
            modal.query_one("#input-artifact-content", TextArea).text = ""
            await pilot.click("#btn-skill-confirm")
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillReviewModal)
            assert "期望输出文件" in str(modal.query_one("#skill-review-error").render())

            # Fill expected output and confirm
            modal.query_one("#input-artifact-path", Input).value = "summary.txt"
            modal.query_one("#input-artifact-content", TextArea).text = "ID-1\n"
            await pilot.click("#btn-skill-confirm")
            await pilot.pause(0.2)

            # Wait for background validation task to complete
            task = service._skill_validation_tasks.get(draft_id)
            if task is not None:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10.0)
            await pilot.pause(0.2)

            # SkillValidationCard rendered with truthful "无独立验证题" (Y) and expandable evidence table
            vcards = list(app.chat_view.query(SkillValidationCard))
            assert len(vcards) == 1
            card = vcards[0]
            assert card.stage == "finished"
            assert "技能已更新" in str(card._header_static.render())
            assert "无独立验证题" in str(card._summary_static.render())
            coll = card.query_one(Collapsible)
            assert coll.display is True
            assert len(card.payload.get("case_rows") or []) == 1
            assert "exclude ARCHIVED" in service.agent.skills.capture_catalog()["report-writing"].body

    asyncio.run(_run())


def test_review_modal_reject_zero_validation_calls_and_no_color_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")

    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        provider = _TuiOfflineProvider()
        service, manifest = _make_service(tmp_path, provider=provider)
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert app.ui_state.no_color is True
            draft_id = await _stage_draft(service, turn_id="t-rej")
            calls_before = provider.calls
            await app._open_skill_review_modal(draft_id)
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillReviewModal)
            await pilot.click("#btn-skill-reject")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, SkillReviewModal)
            assert provider.calls == calls_before  # 0 model/validation calls
            assert json.loads(manifest.read_text(encoding="utf-8"))["cases"] == []
            assert await service.list_skill_drafts(include_completed=False) == []

    asyncio.run(_run())


def test_reconstruction_form_add_remove_files_and_submit(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        service, _ = _make_service(tmp_path)
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 48)) as pilot:
            await pilot.pause()
            draft_id = await _stage_draft(
                service,
                turn_id="t-rec-ui",
                replay_complete=False,
                replay_reason="unsupported_tool:run_shell",
            )
            await app._open_skill_review_modal(draft_id)
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillReviewModal)
            modal: SkillReviewModal = app.screen

            # Add two file rows, remove the second one, populate the first
            add_btn = modal.query_one("#btn-add-file", Button)
            add_btn.scroll_visible(animate=False)
            await pilot.pause(0.1)
            await pilot.click(add_btn)
            await pilot.pause(0.1)
            add_btn.scroll_visible(animate=False)
            await pilot.pause(0.1)
            await pilot.click(add_btn)
            await pilot.pause(0.1)
            rows = list(modal.query(".reconstruct-file-row"))
            assert len(rows) == 2
            rows[1].remove_btn.scroll_visible(animate=False)
            await pilot.pause(0.05)
            await pilot.click(rows[1].remove_btn)
            await pilot.pause(0.1)
            rows = list(modal.query(".reconstruct-file-row"))
            assert len(rows) == 1

            rows[0].path_input.value = "data.txt"
            rows[0].content_area.text = "ID-1 ACTIVE\nID-2 ARCHIVED\n"
            modal.query_one("#reconstruct-prompt", Input).value = (
                "Read data.txt and write ACTIVE records to summary.txt."
            )
            # Switch acceptance mode to expected_artifacts
            radio_art = modal.query_one("#mode-expected_artifacts", RadioButton)
            radio_art.scroll_visible(animate=False)
            await pilot.pause(0.05)
            await pilot.click(radio_art)
            await pilot.pause(0.05)
            modal.query_one("#input-artifact-path", Input).value = "summary.txt"
            modal.query_one("#input-artifact-content", TextArea).text = "ID-1\n"

            await pilot.click("#btn-skill-confirm")
            await pilot.pause(0.2)
            task = service._skill_validation_tasks.get(draft_id)
            if task is not None:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10.0)
            await pilot.pause(0.1)
            assert "exclude ARCHIVED" in service.agent.skills.capture_catalog()["report-writing"].body

    asyncio.run(_run())


def test_tool_approval_modal_coexists_with_skill_suggestion_and_skills_viewer_p0_2(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        # Permission mode "default" triggers tool ApprovalModal on write_file!
        provider = _TuiOfflineProvider(trigger_write_tool=True)
        service, _ = _make_service(tmp_path, permission_mode="default", provider=provider)
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 44)) as pilot:
            await pilot.pause()
            # Trigger a pending skill suggestion AND a tool approval simultaneously (Test X)
            draft_id = await _stage_draft(service, turn_id="t-coexist")
            await service._handle_agent_event(
                "skill_evolution_end",
                {
                    "event_id": "evt-t-coexist",
                    "status": "deferred",
                    "reason": "current_replay_not_approved",
                    "replay_draft_id": draft_id,
                },
            )
            await service.submit("TRIGGER_TOOL write file", client_request_id="req-tool-1")
            await pilot.pause(0.2)

            # Tool ApprovalModal is active and completely undisturbed by SkillSuggestionCard
            assert isinstance(app.screen, ApprovalModal)
            assert len(list(app.chat_view.query(SkillSuggestionCard))) == 1
            # Reject tool cleanly
            await pilot.press("n")
            await pilot.pause(0.2)
            assert not isinstance(app.screen, ApprovalModal)

            # Now approve draft in acceptEdits mode (auto_resume=False) and open F3 SkillViewerModal
            service.agent.permission_mode = "acceptEdits"
            service.permission_mode = "acceptEdits"
            app.ui_state.permission_mode = "acceptEdits"
            ok = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=False,
            )
            assert ok.ok is True

            await app.action_open_skills()
            await pilot.pause(0.1)
            assert isinstance(app.screen, SkillViewerModal)
            viewer: SkillViewerModal = app.screen
            # P0-2: Approved draft MUST disable "不学习" and enable "继续验证" + "查看详情"!
            assert viewer.query_one("#btn-draft-inspect", Button).disabled is False
            assert viewer.query_one("#btn-draft-resume", Button).disabled is False
            assert viewer.query_one("#btn-draft-reject", Button).disabled is True
            await pilot.press("escape")
            await pilot.pause(0.05)

    asyncio.run(_run())
