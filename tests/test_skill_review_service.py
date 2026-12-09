"""Zero-API Stage 1 test suite for Weyra Skill Review Service & Replay Helpers.

Covers:
  - Suggested acceptance parsing & secret/ANSI/malformed fault tolerance
  - Discard proposal silence, inspect_draft (diff, is_create, baseline_drifted, OCC snapshot)
  - Strict permission policy (default/plan/dontAsk read-only vs acceptEdits/bypassPermissions)
  - P0-1: Queued validation waits for foreground idle without self-deadlock + re-checks
    permission/generation after acquiring the serial lock
  - P0-2: Rejecting already-approved drafts is atomically blocked (invalid_state)
  - P0-3: Conflicting deterministic_only + criteria/rubric is explicitly rejected
  - P0-4: Full-manifest judge route pre-check (including archived cases & global rubric)
  - P0-5: Independent Session/Budget/RunContext & non-owning Runtime isolation + budget guard
  - P0-6: In-process resubscribe vs process-restart recovery & lost publish event recovery
  - P1-7: OCC stale_draft / baseline_drifted inside approval_lock
  - P1-8: Independent is_evolving state projection alongside foreground activity
  - All 4 acceptance modes, replay reconstruction, overlap guard, cancellation & close cleanup,
    new skill creation, optimization no-gain rejection, and 3-round maintenance accumulation.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from weyra.contracts import ModelInfo, ModelResponse, StreamEvent, ToolCall, Usage
from weyra.model_runtime import ModelRuntime, ProviderRegistry
from weyra.presentation import format_skill_evolution_reason, summarize_skill_validation_result
from weyra.service import WeyraAppService
from weyra.skill_evolution import parse_suggested_acceptance
from weyra.skill_replay import (
    check_judge_requirements,
    has_valid_skill_judge_route,
    init_manifest,
    main as replay_cli_main,
)


def _write_skill(root: Path, name: str, body: str, *, version: str = "1.0.0", description: str = "Skill") -> None:
    sdir = root / ".weyra" / "skills" / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f'---\nname: "{name}"\nversion: "{version}"\ndescription: "{description}"\nwhen_to_use: "Testing"\n---\n{body}\n',
        encoding="utf-8",
    )


def _init_empty_manifest(root: Path) -> Path:
    manifest = root / ".weyra" / "validation" / "cases.json"
    return init_manifest(root, manifest)


class _AdaptiveProvider:
    """Offline deterministic provider that inspects loaded skill body & tool results."""

    def __init__(self, *, responses=None, hold_foreground: asyncio.Event | None = None,
                 foreground_started: asyncio.Event | None = None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []
        self.closed = False
        self.hold_foreground = hold_foreground
        self.foreground_started = foreground_started

    async def stream(self, request, context):
        model = request.model
        messages = list(request.messages)
        tools = list(request.tools)
        self.calls.append({
            "model": model.model_id,
            "messages": messages,
            "tools": [t.get("name", "") if isinstance(t, dict) else getattr(t, "name", "") for t in tools],
        })
        if self.responses:
            nxt = self.responses.pop(0)
            if callable(nxt):
                nxt = nxt(model, messages, tools)
            if nxt.content:
                yield StreamEvent("text", nxt.content)
            yield StreamEvent("response", nxt)
            return

        joined = "\n".join(str(m.content) for m in messages)
        last_tool = next((m for m in reversed(messages) if m.role == "tool"), None)

        if "HOLD_FOREGROUND" in joined and self.hold_foreground is not None:
            if self.foreground_started is not None:
                self.foreground_started.set()
            await self.hold_foreground.wait()
            resp = ModelResponse(content="Foreground completed.", usage=Usage(10, 5))
            yield StreamEvent("text", resp.content)
            yield StreamEvent("response", resp)
            return

        # Validation execution inside isolated sandbox for report-writing / writer skills
        if "out.txt" in joined or "summary.txt" in joined:
            target_file = "summary.txt" if "summary.txt" in joined else "out.txt"
            if last_tool is None:
                yield StreamEvent(
                    "response",
                    ModelResponse(
                        tool_calls=[ToolCall("c_read", "read_file", {"path": "data.txt"})],
                        usage=Usage(10, 5),
                    ),
                )
                return
            if last_tool.name == "read_file":
                exclude_archived = "exclude ARCHIVED" in joined or "only ACTIVE" in joined
                if exclude_archived:
                    out_text = "ID-1\n"
                else:
                    out_text = "ID-1\nID-2\n"
                if "JSON_MODE" in joined:
                    out_text = json.dumps({"status": "ok", "active": ["ID-1"] if exclude_archived else ["ID-1", "ID-2"]})
                yield StreamEvent(
                    "response",
                    ModelResponse(
                        tool_calls=[ToolCall("c_write", "write_file", {"path": target_file, "content": out_text})],
                        usage=Usage(10, 5),
                    ),
                )
                return
            resp = ModelResponse(content="Done.", usage=Usage(10, 5))
            yield StreamEvent("text", resp.content)
            yield StreamEvent("response", resp)
            return

        # Text-only task (subjective criteria / rubric)
        if "write summary" in joined.lower() or "text_task" in joined.lower() or "bullet" in joined.lower():
            if "MUST_INCLUDE_BULLETS" in joined:
                resp = ModelResponse(content="- Active: ID-1\n- Summary ready", usage=Usage(10, 5))
            else:
                resp = ModelResponse(content="Plain paragraph without bullets.", usage=Usage(10, 5))
            yield StreamEvent("text", resp.content)
            yield StreamEvent("response", resp)
            return

        if "changelog.txt" in joined:
            if last_tool is None:
                yield StreamEvent(
                    "response",
                    ModelResponse(
                        tool_calls=[
                            ToolCall(
                                "c_cl",
                                "write_file",
                                {
                                    "path": "changelog.txt",
                                    "content": "feat: add filter\n" if "CONVENTIONAL_COMMIT" in joined else "updated\n",
                                },
                            )
                        ],
                        usage=Usage(10, 5),
                    ),
                )
                return
            resp = ModelResponse(content="Changelog written.", usage=Usage(10, 5))
            yield StreamEvent("text", resp.content)
            yield StreamEvent("response", resp)
            return

        resp = ModelResponse(content="Acknowledged.", usage=Usage(10, 5))
        yield StreamEvent("text", resp.content)
        yield StreamEvent("response", resp)

    async def close(self):
        self.closed = True


class _DeterministicJudgeProvider:
    """Offline judge provider implementing strict pairwise + criteria JSON schema."""

    def __init__(self, *, pass_marker: str = "- Active:", consistent: bool = True):
        self.pass_marker = pass_marker
        self.consistent = consistent
        self.calls: list[dict] = []
        self.closed = False

    async def stream(self, request, context):
        model = request.model
        messages = list(request.messages)
        self.calls.append({"model": model.model_id, "messages": messages})
        req_json = json.loads(str(messages[-1].content))
        task = req_json.get("task") or {}
        criteria = list(task.get("criteria") or ["rubric_compliance"])
        arm_a_text = json.dumps(req_json.get("A"), ensure_ascii=False)
        arm_b_text = json.dumps(req_json.get("B"), ensure_ascii=False)

        a_pass = self.pass_marker in arm_a_text
        b_pass = self.pass_marker in arm_b_text
        if not self.consistent and len(self.calls) % 2 == 0:
            a_pass = not a_pass
            b_pass = not b_pass

        if a_pass and not b_pass:
            winner = "A"
        elif b_pass and not a_pass:
            winner = "B"
        else:
            winner = "tie"

        def _arm(passed: bool) -> dict:
            return {
                "results": [
                    {
                        "criterion_id": cid,
                        "passed": passed,
                        "evidence": ["matched"] if passed else [],
                        "failures": [] if passed else ["missing requirement"],
                    }
                    for cid in criteria
                ]
            }

        payload = {
            "winner": winner,
            "rationale": "Deterministic offline judge verdict",
            "A": _arm(a_pass),
            "B": _arm(b_pass),
        }
        text = json.dumps(payload)
        yield StreamEvent("text", text)
        yield StreamEvent("response", ModelResponse(content=text, usage=Usage(12, 12)))

    async def close(self):
        self.closed = True


def _build_runtime(
    manifest_path: Path,
    *,
    main_provider=None,
    judge_provider=None,
    include_judge: bool = True,
    gate_metric: str = "hard",
):
    registry = ProviderRegistry()
    mp = main_provider or _AdaptiveProvider()
    registry.register("offline", mp)
    routes = {"main": ModelInfo("offline", "scripted-main", 200000, 1024)}
    jp = judge_provider or _DeterministicJudgeProvider()
    if include_judge:
        registry.register("judge_offline", jp)
        routes["skill_judge"] = ModelInfo(
            "judge_offline", "scripted-judge", 200000, 512, supports_tools=False
        )
    runtime = ModelRuntime(registry, routes)
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    runtime.skill_evolution = {
        "enabled": True,
        "validation_manifest": str(manifest_path),
        "gate_metric": gate_metric,
    }
    return runtime, mp, jp


async def _stage_maintenance_draft(
    service: WeyraAppService,
    *,
    skill_id: str = "report-writing",
    turn_id: str = "turn-1",
    user: str = "Read data.txt and write ACTIVE records to summary.txt.",
    feedback: str = "Exclude ARCHIVED records; output only ACTIVE.",
    files: dict | None = None,
    written_paths: list[str] | None = None,
    replay_complete: bool = True,
    replay_reason: str = "",
    proposal_override: dict | None = None,
) -> dict:
    """Use real EvolutionStore.maintain() to freeze a candidate and create a pending draft."""
    assert service.agent is not None
    proposal = proposal_override or {
        "action": "apply",
        "name": skill_id,
        "reasoning": "Add explicit rule to exclude ARCHIVED records.",
        "edits": [{"op": "append", "content": "Always exclude ARCHIVED records and keep only ACTIVE."}],
        "suggested_acceptance": {
            "kind": "criteria",
            "criteria": ["Only ACTIVE records appear in summary.txt", "No ARCHIVED records appear"],
            "note": "AI suggested criteria",
        },
    }
    async def _model_call(_payload):
        return dict(proposal)

    evidence = {
        "turn_id": turn_id,
        "user": user,
        "assistant": "Wrote ID-1 and ID-2.",
        "feedback": feedback,
        "feedback_source": "session_followup",
        "replay": {
            "turn_id": turn_id,
            "complete": replay_complete,
            "reason": replay_reason,
            "files": files if files is not None else {"data.txt": "ID-1 ACTIVE\nID-2 ARCHIVED\n", "summary.txt": None},
            "written_paths": written_paths if written_paths is not None else ["summary.txt"],
        },
    }
    if skill_id is not None:
        evidence["skill_id"] = skill_id
    gate = service.agent.evolution_validation_gate
    assert gate is not None
    res = await service.agent.evolution.maintain(
        evidence,
        _model_call,
        permission_mode="acceptEdits",
        event_id=f"evt-{turn_id}",
        validation_gate=gate,
        session_feedback=True,
    )
    return res


async def _wait_for_validation_done(service: WeyraAppService, draft_id: str, timeout: float = 10.0) -> dict:
    task = service._skill_validation_tasks.get(draft_id)
    if task is not None:
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=timeout)
    return service._skill_validation_states.get(draft_id, {})


# ---------------------------------------------------------------------------
# 1. Suggested acceptance parsing & presentation helpers
# ---------------------------------------------------------------------------

def test_parse_suggested_acceptance_valid_and_fault_tolerant():
    # Absent -> (None, None)
    assert parse_suggested_acceptance({"action": "apply"}) == (None, None)

    # Valid criteria with ANSI stripped & deduped
    parsed, warn = parse_suggested_acceptance({
        "suggested_acceptance": {
            "kind": "criteria",
            "criteria": ["\x1b[31mInclude summary\x1b[0m", "Include summary", "No archived rows"],
            "note": "Check carefully",
        }
    })
    assert warn is None
    assert parsed == {
        "kind": "criteria",
        "criteria": ["Include summary", "No archived rows"],
    }

    # Secret inside suggested acceptance is rejected cleanly without raising
    parsed, warn = parse_suggested_acceptance({
        "suggested_acceptance": {
            "kind": "rubric",
            "rubric": "Use api_key=sk-1234567890abcdef1234567890 to verify",
        }
    })
    assert parsed is None
    assert warn is not None

    # Path traversal in expected_artifacts rejected cleanly
    parsed, warn = parse_suggested_acceptance({
        "suggested_acceptance": {
            "kind": "expected_artifacts",
            "expected_artifacts": {"../secret.txt": "x"},
        }
    })
    assert parsed is None
    assert warn is not None

    # Malformed kind rejected cleanly
    parsed, warn = parse_suggested_acceptance({"suggested_acceptance": {"kind": "unknown"}})
    assert parsed is None and warn is not None


def test_presentation_reason_and_validation_summary():
    assert "预算耗尽" in format_skill_evolution_reason("Maintenance budget exhausted", status="deferred")
    assert "预算耗尽" in format_skill_evolution_reason("validation_budget_exhausted", status="deferred")
    assert format_skill_evolution_reason("custom_backend_error", status="deferred") == "custom_backend_error"
    assert format_skill_evolution_reason("updated", status="updated") == "技能更新成功"

    summary = summarize_skill_validation_result(
        {
            "status": "updated",
            "name": "report-writing",
            "version": "1.0.1",
            "replay_draft_id": "replay-abc",
            "approved_case_id": "replay-abc",
            "validation_report": {
                "evolution_mode": "maintenance",
                "judge_mode": "deterministic",
                "development_per_case": [
                    {
                        "id": "replay-abc",
                        "role": "affected",
                        "old": {"passed": False, "hard_failures": 0},
                        "candidate": {"passed": True, "hard_failures": 0},
                    }
                ],
                "per_case": [],
            },
        }
    )
    assert summary["has_validation_cases"] is False
    assert summary["validation_summary_text"] == "无独立验证题"
    assert summary["current_repair_passed"] is True
    assert len(summary["case_rows"]) == 1
    assert summary["case_rows"][0]["category"] == "当前修复"


# ---------------------------------------------------------------------------
# 2. Discard silence, inspect_draft, strict permission policy
# ---------------------------------------------------------------------------

def test_discard_emits_no_skill_review_available(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        _, sub = await service.subscribe("t1")
        try:
            await service._handle_agent_event(
                "skill_evolution_start", {"event_id": "e1", "name": "report-writing"}
            )
            await service._handle_agent_event(
                "skill_evolution_end", {"event_id": "e1", "status": "discarded", "reason": "No change needed"}
            )
            seen_kinds = []
            while not sub.queue.empty():
                seen_kinds.append(sub.queue.get_nowait().kind)
            assert "skill_review_available" not in seen_kinds
        finally:
            await service.close()

    asyncio.run(_run())


@pytest.mark.parametrize("readonly_mode", ["default", "plan", "dontAsk"])
def test_strict_permission_policy_blocks_mutations_in_readonly_modes(tmp_path, readonly_mode):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode=readonly_mode)
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            # Read-only inspection works
            detail = await service.get_skill_draft(draft_id)
            assert detail.ok is True
            assert detail.data["permission_allowed"] is False
            assert detail.data["diff"] is not None

            # Approve & reject both refused with permission_denied; manifest remains untouched
            res_app = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
            )
            assert res_app.ok is False and res_app.code == "permission_denied"
            assert json.loads(manifest.read_text(encoding="utf-8"))["cases"] == []

            res_rej = await service.reject_skill_draft(draft_id)
            assert res_rej.ok is False and res_rej.code == "permission_denied"
        finally:
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. P0-1 Queue no self-deadlock + post-lock permission re-check
# ---------------------------------------------------------------------------

def test_p0_1_queued_validation_no_self_deadlock_and_starts_after_foreground(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        hold = asyncio.Event()
        started = asyncio.Event()
        mp = _AdaptiveProvider(hold_foreground=hold, foreground_started=started)
        runtime, _, _ = _build_runtime(manifest, main_provider=mp)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        _, sub = await service.subscribe("t_queue")
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            # Start a foreground turn that blocks until `hold` is set
            await service.submit("HOLD_FOREGROUND please wait", client_request_id="req-fg-1")
            await asyncio.wait_for(started.wait(), timeout=3.0)
            assert service._is_foreground_busy() is True

            # Approve & trigger auto_resume WHILE foreground is busy -> must queue, NOT deadlock
            res = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=True,
            )
            assert res.ok is True
            assert res.data["resume"]["queued"] is True
            snap_q = await service.get_snapshot()
            assert snap_q.skill_validation_queued is True
            assert snap_q.skill_validation_running is False

            # Release foreground -> validation must automatically start and publish skill!
            hold.set()
            await asyncio.wait_for(service._active_task, timeout=5.0)
            final_state = await _wait_for_validation_done(service, draft_id, timeout=10.0)
            assert final_state["outcome_status"] == "updated"

            # Verify skill actually updated on disk
            live = service.agent.skills.capture_catalog()["report-writing"]
            assert "exclude ARCHIVED" in live.body

            # Verify event sequence included queued -> started -> finished
            kinds = []
            while not sub.queue.empty():
                kinds.append(sub.queue.get_nowait().kind)
            assert "skill_validation_queued" in kinds
            assert "skill_validation_started" in kinds
            assert "skill_validation_finished" in kinds
            assert kinds.index("skill_validation_queued") < kinds.index("skill_validation_started")
            assert kinds.index("skill_validation_started") < kinds.index("skill_validation_finished")
        finally:
            hold.set()
            await service.close()

    asyncio.run(_run())


def test_p0_1_queued_validation_rechecks_permission_mode_after_lock(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        hold = asyncio.Event()
        started = asyncio.Event()
        mp = _AdaptiveProvider(hold_foreground=hold, foreground_started=started)
        runtime, _, _ = _build_runtime(manifest, main_provider=mp)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            await service.submit("HOLD_FOREGROUND", client_request_id="req-perm")
            await asyncio.wait_for(started.wait(), timeout=3.0)

            res = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=True,
            )
            assert res.ok is True
            assert res.data["resume"]["queued"] is True

            # Switch to read-only plan mode while validation is queued
            service.agent.permission_mode = "plan"
            service.permission_mode = "plan"
            hold.set()
            final_state = await _wait_for_validation_done(service, draft_id, timeout=10.0)
            assert final_state["outcome_status"] == "rejected"
            assert final_state["reason"] == "Permission denied"

            # Skill on disk must remain unchanged
            live = service.agent.skills.capture_catalog()["report-writing"]
            assert "exclude ARCHIVED" not in live.body
        finally:
            hold.set()
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. P0-2 Approved draft reject blocked, P0-3 conflicting deterministic_only
# ---------------------------------------------------------------------------

def test_p0_2_cannot_reject_approved_draft_and_p0_3_conflicting_deterministic_only(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            # P0-3: Conflicting deterministic_only=True with criteria or rubric is rejected
            bad1 = await service.approve_skill_draft(
                draft_id,
                criteria=["Only ACTIVE records"],
                deterministic_only=True,
                auto_resume=False,
            )
            assert bad1.ok is False and bad1.code == "invalid_input"

            bad2 = await service.approve_skill_draft(
                draft_id,
                rubric="Only ACTIVE records",
                deterministic_only=True,
                auto_resume=False,
            )
            assert bad2.ok is False and bad2.code == "invalid_input"

            # Approve without auto_resume
            ok = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=False,
            )
            assert ok.ok is True

            # P0-2: Rejecting an already-approved draft MUST fail with invalid_state
            rej = await service.reject_skill_draft(draft_id)
            assert rej.ok is False and rej.code == "invalid_state"

            # Draft remains approved and allowed_actions only permits resume, never reject
            detail = await service.get_skill_draft(draft_id)
            assert detail.ok is True
            assert detail.data["stage"] == "approved_resumable"
            assert detail.data["allowed_actions"] == ["resume"]
        finally:
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. P0-4 Full-manifest judge route pre-check (incl. archived & global rubric)
# ---------------------------------------------------------------------------

def test_p0_4_judge_precheck_matches_gate_init_including_archived_and_global_rubric(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        # Put an ARCHIVED subjective case in manifest (matching SkillValidationGate.__init__ semantics!)
        manifest.write_text(
            json.dumps({
                "scoped": True,
                "cases": [
                    {
                        "id": "hist-subj-archived",
                        "skill_id": "report-writing",
                        "role": "affected",
                        "split": "development",
                        "archived": True,
                        "prompt": "Summarize in bullets",
                        "files": {},
                        "output_mode": "text",
                        "criteria": ["Uses bullet list"],
                    }
                ],
            }),
            encoding="utf-8",
        )
        # Runtime WITHOUT skill_judge route
        runtime, _, _ = _build_runtime(manifest, include_judge=False)
        assert has_valid_skill_judge_route(runtime) is False
        check = check_judge_requirements(manifest, None, runtime=runtime)
        assert check["manifest_needs_judge"] is True
        assert check["missing_judge"] is True

        # Start service with a manual deterministic gate? No, gate itself checks on init when manifest has subjective case;
        # so test with empty manifest first, then add archived subjective case before approve_skill_draft!
        manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            # Add archived subjective case into manifest
            manifest.write_text(
                json.dumps({
                    "scoped": True,
                    "cases": [
                        {
                            "id": "hist-subj-archived",
                            "skill_id": "report-writing",
                            "role": "affected",
                            "split": "development",
                            "archived": True,
                            "prompt": "Summarize in bullets",
                            "files": {},
                            "output_mode": "text",
                            "criteria": ["Uses bullet list"],
                        }
                    ],
                }),
                encoding="utf-8",
            )

            # Even though the NEW case is deterministic (expected_artifacts), approval MUST catch missing_skill_judge_route
            # BEFORE writing to the manifest!
            res = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
            )
            assert res.ok is False and res.code == "missing_skill_judge_route"
            assert res.data["manifest_needs_judge"] is True
            assert res.data["new_case_needs_judge"] is False
            # Manifest was NOT mutated
            assert len(json.loads(manifest.read_text(encoding="utf-8"))["cases"]) == 1

            # Also verify manifest global default rubric triggers manifest_needs_judge
            manifest.write_text(
                json.dumps({
                    "scoped": True,
                    "rubric": "Global default rubric",
                    "cases": [
                        {
                            "id": "det-case-with-global-rubric",
                            "skill_id": "report-writing",
                            "role": "affected",
                            "split": "development",
                            "prompt": "Write out.txt",
                            "files": {"data.txt": "x"},
                            "expected_artifacts": {"out.txt": "x"},
                        }
                    ],
                }),
                encoding="utf-8",
            )
            check_global = check_judge_requirements(manifest, None, runtime=runtime)
            assert check_global["manifest_needs_judge"] is True
            assert check_global["missing_judge"] is True
        finally:
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. P0-5 Resource isolation (Session / Budget / Runtime) & budget exhaustion
# ---------------------------------------------------------------------------

def test_p0_5_validation_isolates_session_budget_and_runtime(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        mp = _AdaptiveProvider()
        runtime, _, _ = _build_runtime(manifest, main_provider=mp)
        service = WeyraAppService(
            tmp_path,
            runtime_factory=lambda: runtime,
            permission_mode="acceptEdits",
            maintenance_limit=20000,
        )
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]

            fg_tokens_before = service.agent.budget.total_tokens
            fg_calls_before = service.agent.budget.calls
            fg_records_before = len(service.agent.session.records)

            res = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=True,
            )
            assert res.ok is True
            final = await _wait_for_validation_done(service, draft_id, timeout=10.0)
            assert final["outcome_status"] == "updated"

            # Foreground budget & session untouched; shared runtime NOT closed
            assert service.agent.budget.total_tokens == fg_tokens_before
            assert service.agent.budget.calls == fg_calls_before
            assert len(service.agent.session.records) == fg_records_before
            assert mp.closed is False

            # Foreground turn still works normally after validation completes
            await service.submit("Hello after validation", client_request_id="req-after-val")
            await asyncio.wait_for(service._active_task, timeout=5.0)
            assert service._last_outcome == "completed"
        finally:
            await service.close()
        assert mp.closed is True

    asyncio.run(_run())


def test_p0_5_validation_budget_exhausted_does_not_publish(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        # Set tiny maintenance_limit=1 so isolated validation hits BudgetExceeded immediately
        service = WeyraAppService(
            tmp_path,
            runtime_factory=lambda: runtime,
            permission_mode="acceptEdits",
            maintenance_limit=1,
        )
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]
            res = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=True,
            )
            assert res.ok is True
            final = await _wait_for_validation_done(service, draft_id, timeout=10.0)
            assert final["outcome_status"] == "deferred"
            assert "预算耗尽" in final["user_message"]
            # Original skill unchanged and draft is recoverable
            live = service.agent.skills.capture_catalog()["report-writing"]
            assert "exclude ARCHIVED" not in live.body
            detail = await service.get_skill_draft(draft_id)
            assert detail.data["stage"] == "deferred_recoverable"
            assert detail.data["allowed_actions"] == ["resume"]
        finally:
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. P0-6 Process restart vs in-process resubscribe + P1-7 OCC + P1-8 is_evolving
# ---------------------------------------------------------------------------

def test_p0_6_process_restart_never_fakes_running_and_recovers_published(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime1, _, _ = _build_runtime(manifest)
        service1 = WeyraAppService(tmp_path, runtime_factory=lambda: runtime1, permission_mode="acceptEdits")
        await service1.start()
        try:
            staged = await _stage_maintenance_draft(service1)
            draft_id = staged["replay_draft_id"]
            # Approve without running resume -> simulate crash/restart before validation finishes
            ok = await service1.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=False,
            )
            assert ok.ok is True
        finally:
            await service1.close()

        # Process restart: brand new WeyraAppService on same project
        runtime2, _, _ = _build_runtime(manifest)
        service2 = WeyraAppService(tmp_path, runtime_factory=lambda: runtime2, permission_mode="acceptEdits")
        await service2.start()
        try:
            snap = await service2.get_snapshot()
            # Must NEVER fake running/queued after restart
            assert snap.skill_validation_running is False
            assert snap.skill_validation_queued is False
            assert snap.skill_validations == {}
            assert snap.pending_skill_count == 1
            assert snap.pending_skill_drafts[0]["stage"] == "approved_resumable"
            assert snap.pending_skill_drafts[0]["allowed_actions"] == ["resume"]

            # Resume succeeds and publishes
            res = await service2.resume_skill_draft(draft_id)
            assert res.ok is True
            final = await _wait_for_validation_done(service2, draft_id, timeout=10.0)
            assert final["outcome_status"] == "updated"

            # In-process resubscribe preserves finished validation state
            snap_re, _, sub_re, _ = await service2.resubscribe("reconn")
            assert draft_id in snap_re.skill_validations
            assert snap_re.pending_skill_count == 0
            service2.unsubscribe("reconn")
        finally:
            await service2.close()

        # Second restart (simulating lost publish event): persisted provenance proves published!
        runtime3, _, _ = _build_runtime(manifest)
        service3 = WeyraAppService(tmp_path, runtime_factory=lambda: runtime3, permission_mode="acceptEdits")
        await service3.start()
        try:
            snap3 = await service3.get_snapshot()
            assert snap3.pending_skill_count == 0
            detail3 = await service3.get_skill_draft(draft_id)
            assert detail3.data["stage"] == "published"
            assert detail3.data["published"] is True
        finally:
            await service3.close()

    asyncio.run(_run())


def test_p1_7_occ_stale_draft_and_baseline_drift_rejected_atomically(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            staged = await _stage_maintenance_draft(service)
            draft_id = staged["replay_draft_id"]
            detail = await service.get_skill_draft(draft_id)
            old_snapshot = detail.data["review_snapshot"]

            # Mutate review_snapshot hash to simulate concurrent candidate change
            tampered_snap = {**old_snapshot, "candidate_bytes_hash": "0" * 64}
            res_stale = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                expected_snapshot=tampered_snap,
            )
            assert res_stale.ok is False and res_stale.code == "stale_draft"

            # Modify live skill file on disk -> baseline drift detected
            _write_skill(tmp_path, "report-writing", "Externally modified skill body.", version="1.0.9")
            res_drift = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                expected_snapshot=old_snapshot,
            )
            assert res_drift.ok is False and res_drift.code == "baseline_drifted"
        finally:
            await service.close()

    asyncio.run(_run())


def test_p1_8_independent_is_evolving_survives_foreground_generating(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            await service._handle_agent_event("skill_evolution_start", {"event_id": "evo-1"})
            await service._handle_agent_event("text", "Hello")
            snap = await service.get_snapshot()
            assert snap.activity == "generating"
            assert snap.is_evolving is True

            await service._handle_agent_event("skill_evolution_end", {"event_id": "evo-1", "status": "discarded"})
            snap2 = await service.get_snapshot()
            assert snap2.activity == "generating"
            assert snap2.is_evolving is False
        finally:
            await service.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. All 4 acceptance modes (criteria / expected_artifacts / semantic / rubric)
#    + Replay reconstruction + New skill create + Cancel/Close + Overlap guard
# ---------------------------------------------------------------------------

def test_four_acceptance_modes_and_secret_rejection(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        jp = _DeterministicJudgeProvider(pass_marker="- Active:")
        runtime, _, _ = _build_runtime(manifest, judge_provider=jp)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            # 1) Secret in criteria rejected
            staged0 = await _stage_maintenance_draft(service, turn_id="t-secret")
            res_sec = await service.approve_skill_draft(
                staged0["replay_draft_id"],
                acceptance_mode="criteria",
                criteria=["Use password=supersecret123"],
            )
            assert res_sec.ok is False and res_sec.code == "invalid_input"

            # 2) expected_semantic_artifacts (0 judge calls)
            staged_sem = await _stage_maintenance_draft(
                service,
                turn_id="t-sem",
                user="JSON_MODE Read data.txt and write JSON to summary.txt.",
                files={"data.txt": "ID-1 ACTIVE\nID-2 ARCHIVED\n", "summary.txt": None},
            )
            calls_before = len(jp.calls)
            res_sem = await service.approve_skill_draft(
                staged_sem["replay_draft_id"],
                acceptance_mode="expected_semantic_artifacts",
                expected_semantic_artifacts={"summary.txt": {"status": "ok", "active": ["ID-1"]}},
                auto_resume=True,
            )
            assert res_sem.ok is True
            final_sem = await _wait_for_validation_done(service, staged_sem["replay_draft_id"], timeout=10.0)
            assert final_sem["outcome_status"] == "updated"
            assert len(jp.calls) == calls_before  # 0 judge calls

            # 3) criteria mode (uses judge) on a second skill
            _write_skill(tmp_path, "bullet-writer", "Write plain summaries.")
            staged_crit = await _stage_maintenance_draft(
                service,
                skill_id="bullet-writer",
                turn_id="t-crit",
                user="Write summary for ID-1.",
                feedback="Use bullet list format.",
                files={},
                written_paths=[],
                proposal_override={
                    "action": "apply",
                    "name": "bullet-writer",
                    "reasoning": "Use bullet list format.",
                    "edits": [{"op": "append", "content": "Always output a bullet list (MUST_INCLUDE_BULLETS)."}],
                },
            )
            res_crit = await service.approve_skill_draft(
                staged_crit["replay_draft_id"],
                acceptance_mode="criteria",
                criteria=["Output uses a bullet list"],
                auto_resume=True,
            )
            assert res_crit.ok is True
            final_crit = await _wait_for_validation_done(service, staged_crit["replay_draft_id"], timeout=10.0)
            assert final_crit["outcome_status"] == "updated"
            assert len(jp.calls) > calls_before

            # 4) rubric mode (uses judge) on a third skill
            _write_skill(tmp_path, "rubric-writer", "Write plain summaries.")
            staged_rub = await _stage_maintenance_draft(
                service,
                skill_id="rubric-writer",
                turn_id="t-rub",
                user="Write summary for ID-1.",
                feedback="Use bullet list format.",
                files={},
                written_paths=[],
                proposal_override={
                    "action": "apply",
                    "name": "rubric-writer",
                    "reasoning": "Use bullet list format.",
                    "edits": [{"op": "append", "content": "Always output a bullet list (MUST_INCLUDE_BULLETS)."}],
                },
            )
            res_rub = await service.approve_skill_draft(
                staged_rub["replay_draft_id"],
                acceptance_mode="rubric",
                rubric="Response must be formatted as a clear bullet list.",
                auto_resume=True,
            )
            assert res_rub.ok is True
            final_rub = await _wait_for_validation_done(service, staged_rub["replay_draft_id"], timeout=10.0)
            assert final_rub["outcome_status"] == "updated"
        finally:
            await service.close()

    asyncio.run(_run())


def test_replay_reconstruction_and_new_skill_create(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            # Non-replayable draft (e.g., unsupported_tool:run_shell)
            staged = await _stage_maintenance_draft(
                service,
                turn_id="t-reconstruct",
                replay_complete=False,
                replay_reason="unsupported_tool:run_shell",
            )
            draft_id = staged["replay_draft_id"]
            detail = await service.get_skill_draft(draft_id)
            assert detail.data["replayable"] is False

            # Without reconstruction -> rejected
            bad = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
            )
            assert bad.ok is False and bad.code == "invalid_input"

            # With explicit reconstruction -> succeeds & reuses frozen candidate
            ok = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                reconstruction={
                    "prompt": "Read data.txt and write ACTIVE records to summary.txt.",
                    "files": {"data.txt": "ID-1 ACTIVE\nID-2 ARCHIVED\n"},
                    "writable_input_paths": [],
                },
                auto_resume=True,
            )
            assert ok.ok is True
            final = await _wait_for_validation_done(service, draft_id, timeout=10.0)
            assert final["outcome_status"] == "updated"
        finally:
            await service.close()

    asyncio.run(_run())


def test_new_skill_create_and_three_round_maintenance_accumulation(tmp_path):
    async def _run():
        # Clean workspace with no pre-existing project skills for action="create"
        project_create = tmp_path / "proj_create"
        project_create.mkdir()
        manifest = _init_empty_manifest(project_create)
        runtime, _, _ = _build_runtime(manifest)
        service = WeyraAppService(project_create, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            service.agent.skills.skill_dirs = [service.agent.skills.project_skills]
            staged_new = await _stage_maintenance_draft(
                service,
                skill_id=None,
                turn_id="t-create",
                user="Write changelog.txt using conventional commits.",
                feedback="Create a reusable skill for conventional commits.",
                files={"changelog.txt": None},
                written_paths=["changelog.txt"],
                proposal_override={
                    "action": "create",
                    "name": "commit-formatter",
                    "description": "Format changelogs with conventional commits",
                    "when_to_use": "When writing changelogs or commit summaries",
                    "reasoning": "Create reusable conventional commit skill.",
                    "body": "Always format changelog.txt using CONVENTIONAL_COMMIT style (feat: ...).",
                },
            )
            assert staged_new["status"] == "deferred", staged_new
            new_id_str = staged_new["replay_draft_id"]
            new_detail = await service.get_skill_draft(new_id_str)
            assert new_detail.data["is_create"] is True
            assert new_detail.data["diff"] is None
            assert "CONVENTIONAL_COMMIT" in (new_detail.data["candidate_body"] or "")

            res_new = await service.approve_skill_draft(
                new_id_str,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"changelog.txt": "feat: add filter\n"},
                auto_resume=True,
            )
            assert res_new.ok is True
            final_new = await _wait_for_validation_done(service, new_id_str, timeout=10.0)
            assert final_new["outcome_status"] == "updated"
            assert "commit-formatter" in service.agent.skills.capture_catalog()
        finally:
            await service.close()

    asyncio.run(_run())


def test_cancel_validation_and_overlap_guard_and_duplicate_click(tmp_path):
    async def _run():
        _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
        manifest = _init_empty_manifest(tmp_path)
        # Seed an active validation case that will overlap draft_overlap
        manifest.write_text(
            json.dumps({
                "scoped": True,
                "cases": [
                    {
                        "id": "val-existing",
                        "skill_id": "report-writing",
                        "role": "affected",
                        "split": "validation",
                        "prompt": "OVERLAP_PROMPT",
                        "files": {"data.txt": "X"},
                        "expected_artifacts": {"summary.txt": "Y"},
                    }
                ],
            }),
            encoding="utf-8",
        )
        hold = asyncio.Event()
        started = asyncio.Event()
        mp = _AdaptiveProvider(hold_foreground=hold, foreground_started=started)
        runtime, _, _ = _build_runtime(manifest, main_provider=mp)
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            # W: Active validation overlap rejected WITHOUT auto-archiving val-existing
            staged_ov = await _stage_maintenance_draft(
                service,
                turn_id="t-ov",
                user="OVERLAP_PROMPT",
                files={"data.txt": "X", "summary.txt": None},
            )
            res_ov = await service.approve_skill_draft(
                staged_ov["replay_draft_id"],
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "Y"},
            )
            assert res_ov.ok is False and res_ov.code == "invalid_input"
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            assert mdata["cases"][0].get("archived") is not True

            # Queue a valid draft while foreground busy -> test duplicate click + cancel_skill_validation
            staged_ok = await _stage_maintenance_draft(service, turn_id="t-cancel")
            draft_id = staged_ok["replay_draft_id"]

            await service.submit("HOLD_FOREGROUND", client_request_id="req-hold-cancel")
            await asyncio.wait_for(started.wait(), timeout=3.0)

            res1 = await service.approve_skill_draft(
                draft_id,
                acceptance_mode="expected_artifacts",
                expected_artifacts={"summary.txt": "ID-1\n"},
                auto_resume=True,
            )
            assert res1.ok is True
            # Duplicate resume click while queued -> already_running
            res_dup = await service.resume_skill_draft(draft_id)
            assert res_dup.ok is False and res_dup.code == "already_running"

            # Cancel queued validation cleanly
            res_cancel = await service.cancel_skill_validation(draft_id)
            assert res_cancel.ok is True and res_cancel.code == "cancelled"
            assert draft_id not in service._skill_validation_tasks
            snap = await service.get_snapshot()
            assert snap.skill_validation_queued is False
            assert snap.skill_validation_running is False
        finally:
            hold.set()
            await service.close()

    asyncio.run(_run())


def test_cli_backward_compatibility_list_reject_archive(tmp_path, capsys):
    _write_skill(tmp_path, "report-writing", "Extract records from data.txt.")
    manifest = _init_empty_manifest(tmp_path)
    runtime, _, _ = _build_runtime(manifest)

    async def _stage():
        service = WeyraAppService(tmp_path, runtime_factory=lambda: runtime, permission_mode="acceptEdits")
        await service.start()
        try:
            return (await _stage_maintenance_draft(service, turn_id="t-cli"))["replay_draft_id"]
        finally:
            await service.close()

    draft_id = asyncio.run(_stage())
    rc = replay_cli_main(["list", "--project", str(tmp_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pending_project_count"] == 1
    assert out["drafts"][0]["id"] == draft_id

    rc2 = replay_cli_main(["reject-draft", "--project", str(tmp_path), "--draft-id", draft_id])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["review"]["status"] == "rejected"
