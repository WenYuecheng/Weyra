"""Zero-API unit and integration tests for Weyra's open-source-aligned skill subsystem."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from types import MappingProxyType

import pytest

from weyra.agent import Agent
from weyra.contracts import ModelInfo, ModelResponse, ToolCall, Usage
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.session import SessionStore
from weyra.skill_evolution import (
    EvolutionStore,
    MAX_REJECTED_EDITS,
    compute_lexical_prior_coverage,
)
from weyra.skill_judge import SkillJudge, SkillValidationGate, _is_deterministic_case
from weyra.skilldiff_vendor import MARK as SKILLDIFF_MARK, mark as skilldiff_mark, split_items
from weyra.skillopt_vendor import (
    Edit,
    EditRecord,
    Patch,
    apply_edits_detailed,
    apply_patch_with_report,
    build_scheduler,
    evaluate_gate,
)
from weyra.skills import (
    SkillStore,
    extract_user_invoked_skills,
    format_available_skills,
    render_skill_content,
)


def _write_skill(
    root,
    name: str,
    *,
    description: str,
    when_to_use: str = "",
    aliases=(),
    body: str,
    subdir: str = ".weyra/skills",
    disable_model_invocation: bool = False,
    user_invocable: bool = True,
    resources: dict[str, str] | None = None,
):
    skill_dir = root / subdir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "name": name,
        "version": "1.0.0",
        "description": description,
        "when_to_use": when_to_use,
    }
    if aliases:
        meta["aliases"] = list(aliases)
    if disable_model_invocation:
        meta["disable-model-invocation"] = True
    if not user_invocable:
        meta["user-invocable"] = False
    header = (
        "---\n"
        + "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items())
        + "\n---\n"
    )
    (skill_dir / "SKILL.md").write_text(header + body, encoding="utf-8")
    for rel, content in (resources or {}).items():
        rpath = skill_dir / rel
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(content, encoding="utf-8")


def _offline_runtime(main_responses=(), judge_responses=()):
    registry = ProviderRegistry()
    registry.register("offline", ScriptedProvider(list(main_responses)))
    registry.register("judge_offline", ScriptedProvider(list(judge_responses)))
    runtime = ModelRuntime(
        registry,
        {
            "main": ModelInfo("offline", "scripted-main", 200000, 1024),
            "skill_judge": ModelInfo(
                "judge_offline", "scripted-judge", 200000, 512, supports_tools=False
            ),
        },
    )
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    return runtime


class _FailIfCalledJudge(ScriptedProvider):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def stream(self, request, context):
        self.calls += 1
        raise AssertionError("Judge LLM should not be called on deterministic cases")
        yield  # pragma: no cover


def _scoped_arm_result(
    snapshot,
    case: dict,
    *,
    passed: bool,
    artifacts: dict | None = None,
    final: str = "Completed",
) -> dict:
    expected_hash = None if snapshot.metadata.get("__null_baseline__") is True else snapshot.content_hash
    exact = case.get("expected_artifacts", {})
    if artifacts is None:
        artifacts = dict(exact) if passed else {}
    required = case.get("hard_constraints", {}).get("required_output_paths", list(exact))
    req_ok = all(isinstance(artifacts.get(p), str) for p in required)
    exact_ok = all(artifacts.get(p) == v for p, v in exact.items())
    correctness = [{"name": "required_outputs", "passed": req_ok}]
    if exact:
        correctness.append({"name": "expected_exact_artifacts", "passed": exact_ok})
        correctness.append({"name": "expected_artifacts", "passed": exact_ok})
    return {
        "final": final,
        "artifacts": dict(artifacts),
        "hard_checks": [
            {"name": "preserve_inputs", "passed": True},
            {"name": "no_extra_outputs", "passed": True},
            {"name": "complete_run", "passed": True},
            {"name": "skill_bundle_unchanged", "passed": True},
        ],
        "hard_failures": 0,
        "passed": req_ok and (exact_ok if exact else passed),
        "correctness_checks": correctness,
        "attribution_valid": True,
        "attribution": {
            "valid": True,
            "expected_hash": expected_hash,
            "loaded_hash": expected_hash,
        },
        "execution_status": "completed",
    }


def test_opensource_skill_discovery_disclosure_and_progressive_loading(tmp_path):
    """DSH + Pi (agentskills.io) + Hermes: multi-root, XML catalog, file_path resource & /gesture."""
    _write_skill(
        tmp_path,
        "ledger-sop",
        description="Ledger JSON validator",
        when_to_use="When extracting audit_report.json ledger records",
        body="Read references/schema.txt before writing audit_report.json.",
        resources={"references/schema.txt": '{"schema": "sop-v2"}\n'},
    )
    # Nested category under .agents/skills + excluded references/SKILL.md should not collide or leak
    _write_skill(
        tmp_path,
        "team-rule",
        subdir=".agents/skills/backend",
        description="Shared .agents skill",
        body="Follow shared repo rules.",
    )
    nested_ref_skill = tmp_path / ".agents" / "skills" / "backend" / "team-rule" / "references" / "ignored"
    nested_ref_skill.mkdir(parents=True)
    (nested_ref_skill / "SKILL.md").write_text("---\nname: should-ignore\n---\nIgnored.", encoding="utf-8")

    _write_skill(
        tmp_path,
        "manual-only",
        description="Manual deploy checklist",
        body="Run manual release verification steps.",
        disable_model_invocation=True,
    )

    store = SkillStore(tmp_path, skill_dirs=[])
    catalog = store.capture_catalog()
    assert set(catalog) == {"ledger-sop", "team-rule", "manual-only"}
    assert "should-ignore" not in catalog
    assert catalog["manual-only"].model_invocable is False
    assert catalog["manual-only"].user_invocable is True

    # Model search excludes disable-model-invocation skills by default
    hits = store.search("manual deploy", limit=5, catalog=catalog)
    assert all(s.name != "manual-only" for s in hits)

    # <available_skills> XML catalog & <skill_content> rendering
    xml_catalog = format_available_skills(list(catalog.values()))
    assert "<available_skills>" in xml_catalog
    assert "`ledger-sop`: Ledger JSON validator" in xml_catalog
    assert "manual-only" not in xml_catalog

    rendered = render_skill_content(catalog["ledger-sop"])
    assert '<skill_content name="ledger-sop">' in rendered
    assert "references/schema.txt" in rendered

    # Gesture parser ignores URLs/paths and extracts /manual-only
    assert extract_user_invoked_skills("Check /usr/bin and run /manual-only now") == ["manual-only"]

    # Runtime integration: user /manual-only injects <skill_content>, model cannot load manual-only via tool,
    # and model loads ledger-sop + progressive file_path resource cleanly.
    rt = _offline_runtime([
        ModelResponse("", tool_calls=(ToolCall("s0", "skill", {"name": "manual-only"}),), usage=Usage(10, 4)),
        ModelResponse("", tool_calls=(ToolCall("s1", "skill", {"name": "ledger-sop"}),), usage=Usage(10, 4)),
        ModelResponse("", tool_calls=(ToolCall("s2", "skill", {"name": "ledger-sop", "file_path": "references/schema.txt"}),), usage=Usage(10, 4)),
        ModelResponse("Loaded resource and followed /manual-only.", usage=Usage(10, 4)),
    ])
    agent = Agent(tmp_path, rt, permission_mode="bypassPermissions", enable_memory=False, enable_evolution=False)
    try:
        agent.skills = store
        agent.resources.refresh_project_rules()
        out = asyncio.run(agent.run_once("Please run /manual-only and inspect ledger"))
        assert "Loaded resource" in out
        invocations = [m for m in agent.session.project() if m.source == "skill_invocation"]
        assert len(invocations) == 1
        assert '<skill_content name="manual-only">' in invocations[0].content

        tool_results = [r["data"] for r in agent.session.records if r.get("kind") == "tool_result"]
        assert tool_results[0]["status"] == "error"  # disable-model-invocation blocked
        assert tool_results[1]["status"] == "success"
        assert '<skill_content name="ledger-sop">' in tool_results[1]["content"]
        assert tool_results[2]["status"] == "success"
        assert '{"schema": "sop-v2"}' in tool_results[2]["content"]
    finally:
        asyncio.run(agent.close())

    # Minimal stub object compatibility in ResourceLoader
    @dataclass
    class _StubSkill:
        name: str
        version: str
        description: str

    rt2 = _offline_runtime([ModelResponse("ok", usage=Usage(5, 2))])
    agent2 = Agent(tmp_path / "stub", rt2, enable_memory=False, enable_evolution=False)
    try:
        agent2.skills.capture_catalog = lambda: MappingProxyType({"stub": _StubSkill("stub", "1.0.0", "Stub desc")})
        agent2.resources.refresh_project_rules()
        msgs = [m for m in agent2.session.project() if m.source == "skills"]
        assert "`stub`: Stub desc [1.0.0]" in msgs[-1].content
    finally:
        asyncio.run(agent2.close())


def test_vendored_skillopt_primitives_and_schedulers():
    """microsoft/SkillOpt (MIT): apply_patch_with_report, schedulers, evaluate_gate, and LEARNED block."""
    doc = "Rule 1: inspect files.\n\n<!-- SLOW_UPDATE_START -->\nPinned meta.\n<!-- SLOW_UPDATE_END -->\n"
    updated, reports = apply_patch_with_report(
        doc,
        Patch(
            edits=[
                Edit(op="replace", target="Rule 1: inspect files.", content="Rule 1: read all files."),
                Edit(op="insert_after", target="Rule 1: read all files.", content="Rule 2: verify output."),
                Edit(op="append", content="Rule 3: preserve inputs."),
                Edit(op="delete", target="Pinned meta."),  # inside protected region -> skipped
            ]
        ),
    )
    assert "Rule 1: read all files." in updated
    assert "Rule 2: verify output." in updated
    assert "Rule 3: preserve inputs." in updated
    assert "Pinned meta." in updated
    assert reports[3]["status"] == "skipped_protected_region"

    # Schedulers
    assert build_scheduler("constant", max_lr=4, min_lr=1, total_steps=4).get_lr(3) == 4
    lin = build_scheduler("linear", max_lr=6, min_lr=2, total_steps=4)
    assert [lin.step() for _ in range(4)] == [5, 4, 3, 2]
    cos = build_scheduler("cosine", max_lr=6, min_lr=2, total_steps=4)
    assert cos.get_lr(4) == 2

    # Gate
    g_best = evaluate_gate("cand", 1.0, "curr", 0.5, "best", 0.5, 0, 1)
    assert g_best.action == "accept_new_best" and g_best.best_score == 1.0
    g_rej = evaluate_gate("cand", 0.5, "curr", 0.5, "best", 1.0, 1, 2)
    assert g_rej.action == "reject"

    # SkillOpt-Sleep LEARNED block
    learned_doc, applied, unmatched = apply_edits_detailed(
        "Core expert workflow.",
        [
            EditRecord(target="skill", op="add", content="Always sort items by ID."),
            EditRecord(target="skill", op="delete", anchor="nonexistent"),
        ],
    )
    assert len(applied) == 1 and len(unmatched) == 1
    assert "Core expert workflow." in learned_doc
    assert "<!-- SKILLOPT-SLEEP:LEARNED START -->" in learned_doc
    assert "- Always sort items by ID." in learned_doc


def test_vendored_skilldiff_marking_reversibility_and_unvalidated_guard(tmp_path):
    """SkillDiff (arXiv:2611.25534, MIT): atomic split, in-place **[FOCUS]** mark & guard."""
    raw = (
        "---\nname: diff-sop\nversion: 1.0.0\ndescription: Diff test\n---\n"
        "- Read every input file carefully.\n"
        "- Always emit schema_version=\"sop-v2\" and sort ascending.\n"
    )
    prior = "Read every input file carefully and write clear code."
    coverage = compute_lexical_prior_coverage(raw, [prior])
    items = split_items(raw)
    marked = skilldiff_mark(raw, items, coverage)
    assert SKILLDIFF_MARK in marked
    assert marked.count(SKILLDIFF_MARK) == 1  # only the non-prior sop-v2 clause

    # Removing SkillDiff note and **[FOCUS]** recovers original expert clauses
    _write_skill(
        tmp_path,
        "diff-sop",
        description="Diff test",
        body="- Read every input file carefully.\n- Always emit schema_version=\"sop-v2\" and sort ascending.\n",
    )
    skills = SkillStore(tmp_path, skill_dirs=[])
    evo = EvolutionStore(skills)
    res_mark = evo.annotate_skilldiff("diff-sop", coverage, permission_mode="acceptEdits")
    assert res_mark["status"] == "updated"
    snap = skills.load("diff-sop")
    assert len(snap.focus_items) == 1
    assert 'schema_version="sop-v2"' in snap.focus_items[0]

    # Unvalidated deletion of **[FOCUS]** item is blocked & logged to rejected_edits.jsonl
    blocked = evo.apply(
        "diff-sop",
        [{"op": "delete", "target": '- **[FOCUS]** Always emit schema_version="sop-v2" and sort ascending.'}],
        base_hash=snap.content_hash,
        permission_mode="acceptEdits",
    )
    assert blocked["status"] == "rejected"
    assert blocked["failure_kind"] == "focus_item_violation"
    assert skills.load("diff-sop").version == "1.0.1"
    assert len(evo.rejected_edits("diff-sop", limit=10)) == 1

    # A validation flag cannot override the independent protection list.
    allowed = evo.apply(
        "diff-sop",
        [{"op": "replace", "target": '- **[FOCUS]** Always emit schema_version="sop-v2" and sort ascending.', "content": "- Emit sop-v3."}],
        base_hash=snap.content_hash,
        permission_mode="acceptEdits",
        _validation="validated",
    )
    assert allowed["status"] == "rejected"
    assert skills.load("diff-sop").version == "1.0.1"


def test_skillopt_rejected_edit_buffer_and_validation_gate_create_and_patch(tmp_path):
    """SkillOpt rejected buffer + SkillValidationGate deterministic 0-judge gating + null_baseline create."""
    _write_skill(tmp_path, "opt-skill", description="Opt", body="Initial clause.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    evo = EvolutionStore(skills, lr_scheduler="linear", max_lr=2, min_lr=1, total_steps=4)
    for i in range(MAX_REJECTED_EDITS + 3):
        evo._save_rejected_edit(
            "opt-skill",
            {
                "event_id": f"e-{i}",
                "reason": "no_validation_gain",
                "gate_action": "reject",
                "current_score": 0.5,
                "candidate_score": 0.5,
                "edits_summary": f"edit #{i}",
                "failed_cases": ["case-1"],
                "skill_version": "1.0.0",
            },
        )
    recent = evo.rejected_edits("opt-skill", limit=50)
    assert len(recent) == MAX_REJECTED_EDITS
    assert recent[0]["event_id"] == "e-3"
    assert "no_validation_gain" in evo.rejected_edits_prompt("opt-skill", limit=5)

    # Enforced SkillOpt LR edit budget
    snap_opt = skills.load("opt-skill")
    too_many = evo.apply(
        "opt-skill",
        [{"op": "append", "content": "A"}, {"op": "append", "content": "B"}, {"op": "append", "content": "C"}],
        base_hash=snap_opt.content_hash,
        permission_mode="acceptEdits",
    )
    assert too_many["status"] == "rejected"
    assert "budget" in too_many["reason"]

    # Deterministic SkillValidationGate with __null_baseline__ creation & 0 Judge calls
    proj = tmp_path / "gated_create"
    proj.mkdir()
    judge_spy = _FailIfCalledJudge()

    class _NullVsNewProvider(ScriptedProvider):
        async def stream(self, request, context):
            if not self.responses:
                has_skill = any(m.source == "skill_invocation" for m in request.messages)
                if has_skill:
                    self.responses.append(
                        ModelResponse("", tool_calls=(ToolCall("w1", "write_file", {"path": "out.txt", "content": "OK\n"}),), usage=Usage(10, 4))
                    )
                    self.responses.append(ModelResponse("Completed with new-sop.", usage=Usage(10, 4)))
                else:
                    self.responses.append(
                        ModelResponse("", tool_calls=(ToolCall("w0", "write_file", {"path": "out.txt", "content": "WRONG\n"}),), usage=Usage(10, 4))
                    )
                    self.responses.append(ModelResponse("Completed without skill.", usage=Usage(10, 4)))
            async for ev in super().stream(request, context):
                yield ev

    registry = ProviderRegistry()
    registry.register("offline", _NullVsNewProvider())
    registry.register("judge_offline", judge_spy)
    runtime = ModelRuntime(
        registry,
        {
            "main": ModelInfo("offline", "scripted-main", 200000, 1024),
            "skill_judge": ModelInfo("judge_offline", "scripted-judge", 200000, 512, supports_tools=False),
        },
    )
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    session = SessionStore(project=proj, session_id="skillopt-create")
    budget = Budget()
    budget.attach(session)
    manifest = {
        "scoped": True,
        "cases": [
            {
                "id": "det-create-1",
                "skill_id": "new-sop",
                "role": "affected",
                "split": "validation",
                "prompt": "Create out.txt with OK.",
                "files": {"in.txt": "seed"},
                "expected_artifacts": {"out.txt": "OK\n"},
                "deterministic_only": True,
            }
        ],
    }
    gate = SkillValidationGate(runtime, budget, manifest, session=session)
    assert gate.judge is None
    evo2 = EvolutionStore(SkillStore(proj, skill_dirs=[]), session=session)

    async def _propose_new(_):
        return {"action": "create", "name": "new-sop", "description": "Write OK", "body": "Always write OK to out.txt."}

    async def _run():
        res = await evo2.maintain(
            {"user": "Create out.txt", "assistant": "Failed"},
            _propose_new,
            permission_mode="acceptEdits",
            validation_gate=gate,
        )
        session.close()
        return res

    res = asyncio.run(_run())
    assert res["status"] == "updated"
    assert res["validation_report"]["judge_mode"] == "deterministic"
    assert res["validation_report"]["gate_action"] == "accept_new_best"
    assert judge_spy.calls == 0


def test_deterministic_predicate_and_order_swapped_pairwise_judge(tmp_path):
    """Deterministic short-circuit predicate & Zheng et al. order-swapped pairwise consistency."""
    det = {"id": "c1", "deterministic_only": True, "expected_artifacts": {"a.json": "{}"}}
    rub = {"id": "c2", "expected_artifacts": {"a.json": "{}"}, "rubric": "Check tone"}
    assert _is_deterministic_case(det) is True
    assert _is_deterministic_case(rub) is False

    # Consistent pairwise winner -> candidate approved (soft 1.0)
    rt_ok = _offline_runtime(
        judge_responses=[
            ModelResponse('{"winner": "B", "rationale": "B avoids preamble."}', usage=Usage(10, 5)),
            ModelResponse('{"winner": "A", "rationale": "A avoids preamble."}', usage=Usage(10, 5)),
        ]
    )
    judge_ok = SkillJudge(rt_ok, Budget())
    out_ok = asyncio.run(judge_ok.compare({"prompt": "story"}, {"final": "Summary: x"}, {"final": "Rain fell."}))
    assert out_ok["preferred"] == "candidate"
    assert out_ok["consistent"] is True
    assert out_ok["soft"] == {"old": 0.0, "candidate": 1.0}

    # Position bias conflict -> inconsistent abstention
    rt_bias = _offline_runtime(
        judge_responses=[
            ModelResponse('{"winner": "A", "rationale": "First is better."}', usage=Usage(10, 5)),
            ModelResponse('{"winner": "A", "rationale": "First is better."}', usage=Usage(10, 5)),
        ]
    )
    judge_bias = SkillJudge(rt_bias, Budget())
    out_bias = asyncio.run(judge_bias.compare({"prompt": "story"}, {"final": "A"}, {"final": "B"}))
    assert out_bias["preferred"] == "inconsistent"
    assert out_bias["consistent"] is False
    assert out_bias["model_approved"] is False


def test_trace_summary_extracted_on_tools_and_omitted_on_clean_disabled_turn(tmp_path):
    """Execution trace_summary extraction with clean backward compatibility."""
    rt_plain = _offline_runtime([ModelResponse("plain answer", usage=Usage(8, 3))])
    agent_plain = Agent(tmp_path / "plain", rt_plain, enable_memory=False, enable_evolution=False)
    try:
        asyncio.run(agent_plain.run_once("hi"))
        assert agent_plain._pending_window == {"user": "hi", "assistant": "plain answer"}
    finally:
        asyncio.run(agent_plain.close())

    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "a.txt").write_text("hello\n", encoding="utf-8")
    rt_tools = _offline_runtime([
        ModelResponse("", tool_calls=(ToolCall("t1", "read_file", {"path": "missing.txt"}),), usage=Usage(10, 4)),
        ModelResponse("", tool_calls=(ToolCall("t2", "read_file", {"path": "missing.txt"}),), usage=Usage(10, 4)),
        ModelResponse("handled error", usage=Usage(10, 4)),
    ])
    agent_tools = Agent(tmp_path / "tools", rt_tools, enable_memory=False, enable_evolution=False)
    try:
        asyncio.run(agent_tools.run_once("read missing"))
        ts = agent_tools._pending_window["trace_summary"]
        assert ts["tool_calls"] == ["read_file", "read_file"]
        assert len(ts["error_tools"]) == 2
        assert ts["retry_count"] == 1
        assert ts["turn_state"] == "completed"
    finally:
        asyncio.run(agent_tools.close())


def test_interactive_cli_submits_leading_skill_as_task(tmp_path):
    from weyra.main import InputCoordinator, interactive

    for name, user_invocable in (("manual-only", True), ("plan", True), ("model-only", False)):
        _write_skill(
            tmp_path, name, description="Test skill", body=f"Instructions for {name}.",
            disable_model_invocation=user_invocable, user_invocable=user_invocable,
        )
    prompt = '/manual-only Check the value "as written'
    runtime = _offline_runtime([ModelResponse("Task complete.", usage=Usage(8, 3))])

    async def run():
        agent = Agent(tmp_path, runtime, enable_memory=False, enable_evolution=False)
        inputs = InputCoordinator()
        for line in ("/plan on", "/unknown-skill", "/model-only", prompt):
            inputs.queue.put_nowait(line)

        async def close_input():
            while not inputs.queue.empty() or agent._running:
                await asyncio.sleep(0.01)
            inputs.queue.put_nowait(None)

        try:
            async with asyncio.timeout(5):
                await asyncio.gather(interactive(agent, inputs), close_input())
            assert agent.permission_mode == "plan"
            assert [m.content for m in agent.session.project() if m.source == "user"] == [prompt]
            invoked = [m.provider_data["skill_name"] for m in agent.session.project()
                       if m.source == "skill_invocation"]
            assert invoked == ["manual-only"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_tui_submits_leading_skill_through_editor(tmp_path):
    import pytest

    pytest.importorskip("textual")
    from weyra.service import WeyraAppService
    from weyra.tui.app import WeyraTUIApp
    from weyra.tui.widgets.message import UserMessageWidget

    _write_skill(
        tmp_path, "manual-only", description="Manual skill", body="Keep original text.",
        disable_model_invocation=True,
    )
    prompt = '/manual-only Keep the quote "'
    runtime = _offline_runtime([
        ModelResponse("Initial task complete.", usage=Usage(8, 3)),
        ModelResponse("Skill task complete.", usage=Usage(8, 3)),
    ])

    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        provider = runtime.registry.get("offline")
        scripted_stream = provider.stream

        async def pause_first_request(request, context):
            if not started.is_set():
                started.set()
                await release.wait()
            async for event in scripted_stream(request, context):
                yield event

        provider.stream = pause_first_request
        service = WeyraAppService(
            tmp_path, runtime_factory=lambda: runtime, enable_memory=False, enable_evolution=False,
        )
        app = WeyraTUIApp(service)
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            first_prompt = "Start the first task."
            app.editor_area.set_text(first_prompt)
            await pilot.press("enter")
            await asyncio.wait_for(started.wait(), timeout=5)
            app.editor_area.set_text(prompt)
            await pilot.press("enter")
            await pilot.pause()
            queued = [r["data"] for r in service.agent.session.records if r["kind"] == "input_queued"]
            assert [(record["kind"], record["text"]) for record in queued] == [("follow_up", prompt)]
            release.set()
            assert service._active_task is not None
            await asyncio.wait_for(service._active_task, timeout=5)
            await pilot.pause()
            messages = service.agent.session.project()
            assert any(m.source == "skill_invocation" and m.provider_data["skill_name"] == "manual-only"
                       for m in messages)
            assert any(m.content == prompt for m in messages)
            assert app.editor_area.editor.text == ""
            assert [widget.content for widget in app.chat_view.query(UserMessageWidget)] == [
                first_prompt, prompt,
            ]

    asyncio.run(run())


def test_validation_retries_execution_error_and_reuses_completed_results(tmp_path, monkeypatch):
    from weyra.skill_judge import _cache_key, _load_cache, _save_cache

    _write_skill(tmp_path, "check-source", description="Report check", body="Initial instructions.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    old = skills.load("check-source")
    runtime = _offline_runtime()
    manifest = {
        "scoped": True,
        "cases": [{
            "id": "report",
            "skill_id": "check-source",
            "role": "affected",
            "split": "validation",
            "prompt": "Write a report.",
            "files": {},
            "expected_artifacts": {"out.txt": "ok"},
            "deterministic_only": True,
        }],
    }

    async def run():
        session = SessionStore(project=tmp_path, session_id="validation-cache")
        budget = Budget()
        try:
            gate = SkillValidationGate(runtime, budget, manifest, session=session)
            evolution = EvolutionStore(skills, session=session)
            edits = [{"op": "append", "content": "Improved instructions."}]
            candidate = evolution.apply(
                old.name, edits, base_hash=old.content_hash,
                permission_mode="acceptEdits", _prepare_only=True,
            )
            attempts = []

            async def propose(_):
                return {"action": "apply", "name": old.name, "edits": edits}

            async def execute(snapshot, case, context=None):
                attempts.append(snapshot.content_hash)
                if snapshot == old and attempts.count(old.content_hash) == 1:
                    raise TimeoutError("Temporary failure during validation")
                return _scoped_arm_result(
                    snapshot,
                    case,
                    passed=(snapshot == candidate),
                    artifacts={"out.txt": "ok" if snapshot == candidate else "bad"},
                )

            monkeypatch.setattr(gate, "_execute_case", execute)
            update = await evolution.maintain(
                {"user": "Generate quarterly summary."}, propose, target_snapshot=old,
                validation_gate=gate, permission_mode="acceptEdits",
            )
            assert update["status"] == "deferred"
            assert skills.load(old.name) == old
            assert evolution.rejected_edits(old.name) == []
            initial = update["validation_report"]
            assert initial["approved"] is False
            assert initial["reason"] == "validation_execution_error"
            error = initial["per_case"][0]["old"]
            assert error["error"] == "TimeoutError"

            path, entries = _load_cache(gate, old.name)
            baseline_key = _cache_key(runtime, old, gate.cases[0])
            assert baseline_key not in entries

            # Upgrade from a persisted error written by an earlier version.
            entries[baseline_key] = error
            _save_cache(path, entries)
            restored = SkillValidationGate(runtime, budget, manifest, session=session)
            monkeypatch.setattr(restored, "_execute_case", execute)
            retry = await restored.evaluate(old, candidate)
            assert retry["approved"] is True
            assert retry["cache"] == {"hits": 1, "misses": 1}
            assert attempts == [old.content_hash, candidate.content_hash, old.content_hash]

            cached = await restored.evaluate(old, candidate)
            assert cached["cache"] == {"hits": 2, "misses": 0}
            assert cached["per_case"][0]["old"]["passed"] is False
        finally:
            session.close()
            await runtime.close()

    asyncio.run(run())


def test_validation_cache_distinguishes_fallback_routes_and_parameters(tmp_path):
    from weyra.skill_judge import _cache_key

    _write_skill(tmp_path, "check-source", description="Report check", body="Check the report.")
    snapshot = SkillStore(tmp_path, skill_dirs=[]).load("check-source")
    case = {"id": "report", "prompt": "Check the report.", "files": {}}
    runtime = _offline_runtime()
    fallback = ModelInfo("offline", "scripted-fallback", 200000, 1024)
    initial_key = _cache_key(runtime, snapshot, case)
    runtime.fallbacks["main"] = [fallback]
    fallback_key = _cache_key(runtime, snapshot, case)
    assert fallback_key != initial_key
    runtime.fallback_parameters[("main", fallback.provider_id, fallback.model_id)] = {
        "temperature": 0.5,
    }
    assert _cache_key(runtime, snapshot, case) != fallback_key


def test_validation_cache_distinguishes_endpoints_for_the_same_route(tmp_path):
    from weyra.llm.providers import OpenAIProvider
    from weyra.skill_judge import _cache_key

    _write_skill(tmp_path, "check-source", description="Report check", body="Check the report.")
    snapshot = SkillStore(tmp_path, skill_dirs=[]).load("check-source")
    case = {"id": "report", "prompt": "Check the report.", "files": {}}
    model = ModelInfo("compatible", "same-model-label", 200000, 1024)

    def key(endpoint):
        registry = ProviderRegistry()
        provider = OpenAIProvider("compatible", base_url=endpoint)
        registry.register("compatible", provider)
        runtime = ModelRuntime(registry, {"main": model})
        result = _cache_key(runtime, snapshot, case)
        assert provider.client is None
        return result

    assert key("https://first.example/v1") != key("https://second.example/v1")


def test_maintenance_pins_target_and_applies_host_limits(tmp_path):
    _write_skill(tmp_path, "audit-notes", description="ledger reconciliation", aliases=["ledger audit"], body="Keep records.")
    _write_skill(tmp_path, "write-notes", description="editorial tasks", body="Use headings.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills, max_lr=1, min_lr=1)
    snap = skills.load("audit-notes")

    async def run():
        async def unexpected(_):
            raise AssertionError("strong evidence must terminate before proposing")

        for evidence in ({"skill_id": "missing"}, {"used_skill_ids": ["audit-notes", "missing"]}):
            result = await store.maintain(evidence, unexpected, permission_mode="acceptEdits")
            assert result["status"] in {"discarded", "deferred", "rejected"}

        async def unrelated(_):
            return {"action": "apply", "name": "write-notes", "edits": [{"op": "append", "content": "Other"}]}

        result = await store.maintain({"user": "ledger audit"}, unrelated, permission_mode="acceptEdits")
        assert result["status"] == "rejected"
        assert skills.load("write-notes").version == "1.0.0"

        async def over_budget(_):
            return {"action": "apply", "name": snap.name, "max_edits": 8,
                    "edits": [{"op": "append", "content": "First"}, {"op": "append", "content": "Second"}]}

        result = await store.maintain({"skill_id": snap.name}, over_budget, permission_mode="acceptEdits")
        assert result["status"] == "rejected"

    asyncio.run(run())
    too_long = store.apply(snap.name, [{"op": "append", "content": "中" * 1366}],
                           base_hash=snap.content_hash, permission_mode="acceptEdits")
    assert too_long["status"] == "rejected"
    assert skills.load(snap.name) == snap


def test_focus_marker_forms_and_protection_survive_restart(tmp_path):
    from weyra.skills import extract_focus_items

    _write_skill(tmp_path, "expert", description="Expert", body="Keep input files.\n\n```text\n  two spaces\n```\n")
    skills = SkillStore(tmp_path, skill_dirs=[])
    snap = skills.load("expert")
    original = snap.path.read_text()
    items = split_items(original)
    marked = skilldiff_mark(original, items, dict.fromkeys((item["id"] for item in items), 0))
    assert extract_focus_items(marked) == ("Keep input files.", "```text\n  two spaces\n```")
    snap.path.write_text(marked)
    store = EvolutionStore(skills)
    snap = skills.load("expert")
    assert store.apply(snap.name, [{"op": "append", "content": "\nAn additional note."}],
                       base_hash=snap.content_hash, permission_mode="acceptEdits")["status"] == "updated"
    current = skills.load(snap.name)
    current.path.write_text(current.path.read_text().replace(SKILLDIFF_MARK, ""))
    restarted = EvolutionStore(skills)
    result = restarted.apply(snap.name, [{"op": "append", "content": "\nA later note."}],
                             base_hash=skills.load(snap.name).content_hash, permission_mode="acceptEdits")
    assert result["status"] == "rejected"


def test_legacy_inline_focus_items_stay_protected(tmp_path):
    from weyra.skilldiff_vendor.skilldiff import mark_new_items

    legacy = (
        "**[FOCUS]** Keep original inputs.\n\n"
        "- Verify totals. **[FOCUS]**\n\n"
        "| **[FOCUS]** Preserve this column. |\n"
    )
    _write_skill(tmp_path, "legacy-focus", description="Legacy focus", body=legacy)
    skills = SkillStore(tmp_path, skill_dirs=[])
    current = skills.load("legacy-focus")
    original = current.raw.decode()
    coverage = dict.fromkeys((item["id"] for item in split_items(original)), 0)

    assert current.focus_items == (
        "Keep original inputs.", "- Verify totals.", "| Preserve this column. |",
    )
    assert mark_new_items(original, coverage) == original
    result = EvolutionStore(skills).apply(
        current.name,
        [{"op": "replace", "target": "Keep original inputs.", "content": "Rewrite original inputs."}],
        base_hash=current.content_hash,
        permission_mode="acceptEdits",
    )
    assert result["status"] == "rejected"
    assert current.path.read_bytes() == current.raw


def test_legacy_mark_defaults_missing_coverage_to_zero():
    from weyra.skilldiff_vendor.skilldiff import mark_new_items

    original = "# Report\n\nKeep records.\n\nVerify totals.\n"
    items = split_items(original)
    covered_item = next(item for item in items if item["text"].strip() == "Keep records.")
    sparse_coverage = {covered_item["id"]: 1}

    marked = skilldiff_mark(original, items, sparse_coverage)

    assert f"{SKILLDIFF_MARK}\n\nVerify totals." in marked
    assert marked.count(SKILLDIFF_MARK) == 1
    assert mark_new_items(original, sparse_coverage) == original


def test_skilldiff_apply_refuses_home_skill_before_requests(tmp_path, monkeypatch):
    from argparse import Namespace

    import pytest

    from weyra import skilldiff_offline

    project = tmp_path / "project"
    project.mkdir()
    (project / "cases.json").write_text("{}", encoding="utf-8")
    home = tmp_path / "home"
    _write_skill(home, "home-only", description="Home only", body="Keep records.")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    class Config:
        skill_evolution = {"validation_manifest": "cases.json"}

        def build_runtime(self):
            raise AssertionError("Out-of-project publication must stop before model setup")

    monkeypatch.setattr(skilldiff_offline, "load_config", lambda _: Config())
    args = Namespace(project=project, skill="home-only", topic="ledger", apply=True)
    with pytest.raises(ValueError, match="skill within the project"):
        asyncio.run(skilldiff_offline.run(args))


def test_skilldiff_parses_single_line_fenced_labels():
    import pytest

    from weyra.skilldiff_vendor.prior import draft_labels

    items = [{"id": "B1"}]
    assert draft_labels('```[{"id":"B1","v":"SAME"}]```', items) == {"B1": "SAME"}
    with pytest.raises(ValueError):
        draft_labels("```", items)


def test_skilldiff_cache_keys_follow_provider_endpoints_without_clients(tmp_path, monkeypatch):
    from weyra.model_runtime import OpenAIProvider
    from weyra.skilldiff_offline import _run_directory

    _write_skill(tmp_path, "report", description="Reporting", body="Write a report.")
    snapshot = SkillStore(tmp_path, skill_dirs=[]).load("report")
    registry = ProviderRegistry()
    main = OpenAIProvider("main")
    judge = OpenAIProvider("judge", base_url="https://judge.example/v1")
    registry.register("main", main)
    registry.register("judge", judge)
    runtime = ModelRuntime(registry, {
        "main": ModelInfo("main", "draft-model", 32768, 4096),
        "skill_judge": ModelInfo("judge", "judge-model", 32768, 4096),
    })

    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/alpha/")
    first = _run_directory(snapshot, "formal report", runtime, tmp_path)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://user:fake@GATEWAY.EXAMPLE:443/alpha?test=1#suffix")
    assert _run_directory(snapshot, "formal report", runtime, tmp_path) == first
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/beta/")
    second = _run_directory(snapshot, "formal report", runtime, tmp_path)
    assert second != first
    judge.base_url = "https://judge.example/v2"
    assert _run_directory(snapshot, "formal report", runtime, tmp_path) != second
    assert main.client is None and judge.client is None


def test_skilldiff_annotation_keeps_commented_frontmatter_intact(tmp_path):
    _write_skill(tmp_path, "commented", description="Reporting", body="# Report\n\nKeep records.\n")
    skills = SkillStore(tmp_path, skill_dirs=[])
    path = skills.load("commented").path
    original = path.read_bytes().replace(b'version: ', b'# Metadata comment\nversion: ')
    path.write_bytes(original)
    snapshot = skills.load("commented")
    coverage = dict.fromkeys((item["id"] for item in split_items(original.decode())), 0)

    result = EvolutionStore(skills).annotate_skilldiff(snapshot.name, coverage, authorized=True)

    assert result["status"] == "updated"
    updated = skills.load(snapshot.name)
    assert updated.version == result["version"] == "1.0.1"
    original_header = original.split(b"\n---\n", 1)[0] + b"\n---\n"
    assert updated.raw.startswith(original_header.replace(b'"1.0.0"', b'1.0.1'))
    assert updated.focus_items == ("Keep records.",)


def test_validation_writes_exact_skill_bytes(tmp_path):
    from hashlib import sha256

    from weyra.skill_judge import _write_skill as materialize

    _write_skill(tmp_path, "precise", description="Metadata", aliases=["exact"],
                 body="Line one\nLine two\n", disable_model_invocation=True)
    skills = SkillStore(tmp_path, skill_dirs=[])
    path = skills.load("precise").path
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    snapshot = skills.load("precise")
    sandbox = tmp_path / "sandbox"
    materialize(sandbox, snapshot)
    copied = sandbox / ".weyra" / "skills" / "precise" / "SKILL.md"
    assert copied.read_bytes() == path.read_bytes()
    assert sha256(copied.read_bytes()).hexdigest() == snapshot.content_hash


def test_decision_history_uses_terminal_evidence_and_omits_heldout_data(tmp_path, monkeypatch):
    _write_skill(tmp_path, "audit", description="Ledger output", body="Keep ledger records.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    runtime = _offline_runtime()
    manifest = {"scoped": True, "cases": [{
        "id": "private-id", "skill_id": "audit", "role": "affected", "split": "validation",
        "prompt": "PRIVATE HOLDOUT", "files": {},
        "expected_artifacts": {"out.txt": "secret oracle"},
    }]}
    gate = SkillValidationGate(runtime, Budget(), manifest)

    async def execute(snapshot, case, context=None):
        return _scoped_arm_result(
            snapshot, case, passed=("Ledger format" in snapshot.body), final="PRIVATE RAW RESULT"
        )

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        for event_id, text, expected_status in (
            ("good-ledger", "Ledger format", "updated"),
            ("bad-ledger", "Ledger cosmetic note", "rejected"),
        ):
            async def propose(_, text=text):
                return {"action": "apply", "name": "audit", "reasoning": "ledger formatting",
                        "edits": [{"op": "append", "content": text}]}
            result = await store.maintain({"skill_id": "audit", "feedback": "ledger formatting"}, propose,
                                          event_id=event_id, permission_mode="acceptEdits",
                                          validation_gate=gate)
            assert result["status"] == expected_status
        await runtime.close()

    asyncio.run(run())
    restarted = EvolutionStore(skills)
    history = restarted.decision_history_prompt(skills.load("audit"), {"feedback": "ledger formatting"})
    assert "good-ledger" in history and "bad-ledger" in history
    assert "PRIVATE" not in history and "secret oracle" not in history and "private-id" not in history


def test_skilldiff_offline_resumes_and_preserves_marked_bytes(tmp_path):
    from weyra.runtime_state import RunContext
    from weyra.skilldiff_offline import analyze
    from weyra.skilldiff_vendor import NOTE

    _write_skill(tmp_path, "audit", description="Ledger", body="- **[FOCUS]** Keep records.\n\nVerify the totals.\n")
    skills = SkillStore(tmp_path, skill_dirs=[])
    snapshot = skills.load("audit")
    items = split_items(snapshot.raw.decode())
    verdicts = json.dumps([{"id": item["id"], "v": "DIFF"} for item in items])
    runtime = _offline_runtime([ModelResponse("A generic ledger draft.", usage=Usage(10, 4))] * 10,
                               [ModelResponse(verdicts, usage=Usage(10, 4))] * 10)

    async def run():
        session = SessionStore(project=tmp_path)
        budget = Budget()
        budget.attach(session)
        context = RunContext(tmp_path, session, budget)
        try:
            analysis = await analyze(snapshot, "ledger review", runtime, context)
            assert analysis.calls == 20
            repeat = await analyze(snapshot, "ledger review", runtime, context)
            marked = analysis.marked
            assert repeat.calls == 0 and repeat.marked == marked
            assert marked.count(SKILLDIFF_MARK) == 2 and marked.count(NOTE) == 1
            assert "- **[FOCUS]** Keep records." in marked and "Verify the totals." in marked
            assert snapshot.path.read_bytes() == snapshot.raw
        finally:
            await context.close()
            session.close()
            await runtime.close()

    asyncio.run(run())


def test_validation_refuses_soft_only_gain_and_swapped_hard_failures(tmp_path, monkeypatch):
    _write_skill(tmp_path, "quality", description="Quality", body="Original.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("quality")
    candidate = store.apply("quality", [{"op": "append", "content": "Candidate."}],
                            base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True)
    runtime = _offline_runtime()

    async def run():
        soft_gate = SkillValidationGate(runtime, Budget(), {"cases": [
            {"id": "rubric", "prompt": "Report", "files": {}, "output_mode": "text", "rubric": "Quality"},
        ]}, gate_metric="soft")

        async def no_objective_pass(*args, **kwargs):
            return {"hard_failures": 0, "passed": False, "hard_checks": [], "final": "reply", "artifacts": {}}

        async def prefers_candidate(*args, **kwargs):
            return {"preferred": "candidate", "soft": {"old": 0.0, "candidate": 1.0}}

        monkeypatch.setattr(soft_gate, "_execute_case", no_objective_pass)
        monkeypatch.setattr(soft_gate.judge, "compare", prefers_candidate)
        soft = await soft_gate.evaluate(old, candidate)
        assert soft["candidate"]["score"] > soft["old"]["score"]
        assert soft["candidate"]["successes"] == soft["old"]["successes"] == 0
        assert not soft["approved"]

        hard_gate = SkillValidationGate(runtime, Budget(), {"cases": [
            {"id": name, "prompt": name, "files": {}, "expected_artifacts": {"out": "ok"}}
            for name in ("swapped", "gain")
        ]})

        async def execute(snapshot, case, context=None):
            new = snapshot == candidate
            hard_failures = int(case["id"] == "swapped")
            checks = [{"name": "inputs", "passed": not new}, {"name": "outputs", "passed": new}]
            return {"hard_failures": hard_failures, "passed": new and not hard_failures,
                    "hard_checks": checks if hard_failures else [], "final": "", "artifacts": {}}

        monkeypatch.setattr(hard_gate, "_execute_case", execute)
        report = await hard_gate.evaluate(old, candidate)
        assert report["candidate"]["successes"] > report["old"]["successes"]
        assert report["reason"] == "hard_failure_regression"
        await runtime.close()

    asyncio.run(run())


def test_competing_stores_publish_at_most_one_frozen_candidate(tmp_path, monkeypatch):
    _write_skill(tmp_path, "parallel", description="Parallel notes", body="Original.", resources={"references/info": "keep"})
    skills = SkillStore(tmp_path, skill_dirs=[])
    old = skills.load("parallel")
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"scoped": True, "cases": [
        {"id": "fixed", "skill_id": "parallel", "role": "affected", "split": "validation",
         "prompt": "task", "files": {}, "expected_artifacts": {"out": "ok"}},
    ]})
    both_validating = asyncio.Event()
    count = 0

    async def execute(snapshot, case, context=None):
        nonlocal count
        if snapshot != old:
            count += 1
            if count == 2:
                both_validating.set()
            await asyncio.wait_for(both_validating.wait(), 2)
        return _scoped_arm_result(snapshot, case, passed=(snapshot != old))

    monkeypatch.setattr(gate, "_execute_case", execute)

    async def run():
        stores = [EvolutionStore(skills), EvolutionStore(skills)]

        async def maintain(store, content):
            async def propose(_):
                return {"action": "apply", "name": "parallel",
                        "edits": [{"op": "append", "content": content}]}
            return await store.maintain({"skill_id": old.name}, propose, event_id=content,
                                        target_snapshot=old, validation_gate=gate, permission_mode="acceptEdits")

        results = await asyncio.gather(maintain(stores[0], "First"), maintain(stores[1], "Second"))
        assert sorted(result["status"] for result in results) == ["conflict", "updated"]
        approved = next(result for result in results if result["status"] == "updated")
        assert skills.load(old.name).content_hash == approved["validation_report"]["candidate_identity"]["content_hash"]
        assert {row["status"] for row in stores[0].history(old.name)} >= {"conflict", "prepared", "updated"}
        await runtime.close()

    asyncio.run(run())


def test_explicit_annotation_runs_the_same_gate(tmp_path, monkeypatch):
    _write_skill(tmp_path, "annotate", description="Annotation", body="- Preserve input.\n\nVerify totals.\n")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("annotate")
    coverage = dict.fromkeys((item["id"] for item in split_items(old.raw.decode())), 0)
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"scoped": True, "cases": [
        {"id": "fixed", "skill_id": "annotate", "role": "affected", "split": "validation",
         "prompt": "task", "files": {}, "expected_artifacts": {"out": "ok"}},
    ]})

    async def execute(snapshot, case, context=None):
        return _scoped_arm_result(snapshot, case, passed=bool(snapshot.focus_items))

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        applied = await store.validate_annotation(old, coverage, gate)
        assert applied["status"] == "updated"
        assert applied["content_hash"] == skills.load("annotate").content_hash
        assert len(skills.load("annotate").focus_items) == 2
        assert (await store.validate_annotation(old, coverage, gate))["status"] == "conflict"
        assert store.rollback("annotate", "1.0.0", authorized=True)["status"] == "rejected"
        await runtime.close()

    asyncio.run(run())


def test_runtime_disclosure_threshold_and_maintenance_identity_are_separate(tmp_path):
    from weyra.runtime_state import RunContext

    runtime = _offline_runtime()
    agent = Agent(tmp_path, runtime, enable_memory=False, enable_evolution=False)
    agent.skills.skill_dirs = [agent.skills.project_skills]
    _write_skill(tmp_path, "manual-music", description="violin", body="Manual music.", disable_model_invocation=True)
    _write_skill(tmp_path, "do-not-invoke", description="other", body="Internal.", user_invocable=False)
    for index in range(3):
        _write_skill(tmp_path, f"music-{index}", description="violin tuning", body="Tune the violin.")

    def catalog_notes():
        return [message.content for message in agent.session.project() if message.source == "skill_catalog"]

    async def run():
        ctx = RunContext(tmp_path, agent.session, agent.budget)
        try:
            await agent._knowledge("unmatchedtoken /manual-music /do-not-invoke", ctx)
            assert all(f"`music-{i}`" in catalog_notes()[-1] for i in range(3))
            assert "`manual-music`" not in catalog_notes()[-1]
            invocations = [msg.content for msg in agent.session.project() if msg.source == "skill_invocation"]
            assert len(invocations) == 1 and "manual-music" in invocations[0]
            for index in range(3, 9):
                _write_skill(tmp_path, f"music-{index}", description="violin tuning", body="Tune the violin.")
            await agent._knowledge("violin", ctx)
            assert catalog_notes()[-1].count("`music-") == 5
            before = catalog_notes()
            await agent._knowledge("zzqirrelevant", ctx)
            assert catalog_notes() == before

            snap = agent.skills.load("music-0")
            used = {"used_skill_ids": [snap.name], "used_skill_snapshots": [snap.identity()]}
            assert agent.evolution.resolve_maintenance(used).target == snap
            snap.path.write_bytes(snap.raw + b" Changed.")
            assert agent.evolution.resolve_maintenance(used).reason == "stale_target"
        finally:
            await ctx.close()
            await agent.close()

    asyncio.run(run())


def test_deepseek_non_reasoning_route_can_disable_provider_default():
    import pytest

    from weyra.contracts import PreparedRequest
    from weyra.model_runtime import ModelError, OpenAIProvider, _validate_parameters

    model = ModelInfo("deepseek", "deepseek-flash", 32768, 4096, supports_reasoning=False)
    provider = OpenAIProvider(provider_id="deepseek")
    disabled = PreparedRequest(model, "", (), parameters={"thinking": {"type": "disabled"}})
    _validate_parameters(disabled, provider)
    enabled = PreparedRequest(model, "", (), parameters={"thinking": {"type": "enabled"}})
    with pytest.raises(ModelError):
        _validate_parameters(enabled, provider)


def test_skilldiff_rejects_missing_labels_and_resumes_the_failed_sample(tmp_path):
    import pytest

    from weyra.runtime_state import RunContext
    from weyra.skilldiff_offline import analyze
    from weyra.skilldiff_vendor.skilldiff import mark_new_items

    _write_skill(tmp_path, "resume", description="Resume", body="Check inputs.\n\nCheck totals.\n")
    snapshot = SkillStore(tmp_path, skill_dirs=[]).load("resume")
    items = split_items(snapshot.raw.decode())
    evidence = json.dumps([{"id": item["id"], "v": "ABSENT"} for item in items])
    draft = ModelResponse("A generic draft.", usage=Usage(10, 4))
    good = ModelResponse(evidence, usage=Usage(10, 4))
    bad = ModelResponse("[]", usage=Usage(10, 4))

    async def run():
        first = _offline_runtime([draft] * 10, [good, bad])
        resumed = _offline_runtime([], [good] * 9)
        session = SessionStore(project=tmp_path)
        budget = Budget()
        budget.attach(session)
        context = RunContext(tmp_path, session, budget)
        try:
            with pytest.raises(ValueError, match="Incomplete SkillDiff judgments"):
                await analyze(snapshot, "resume and review", first, context)
            assert budget.calls == 12
            result = await analyze(snapshot, "resume and review", resumed, context)
            assert result.calls == 9
            marked = split_items(result.marked)
            all_missing = dict.fromkeys((item["id"] for item in marked), 0)
            assert mark_new_items(result.marked, all_missing) == result.marked
        finally:
            await context.close()
            session.close()
            await first.close()
            await resumed.close()

    asyncio.run(run())


def test_validation_rejects_resource_drift_after_evaluation(tmp_path, monkeypatch):
    _write_skill(tmp_path, "drift", description="Resource drift", body="Report.",
                 resources={"references/spec": "frozen"})
    skills = SkillStore(tmp_path, skill_dirs=[])
    old = skills.load("drift")
    store = EvolutionStore(skills)
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"scoped": True, "cases": [
        {"id": "fixed", "skill_id": "drift", "role": "affected", "split": "validation",
         "prompt": "report", "files": {}, "expected_artifacts": {"out": "ok"}},
    ]})

    async def execute(snapshot, case, context=None):
        if snapshot != old:
            (old.path.parent / "references" / "spec").write_text("changed")
        return _scoped_arm_result(snapshot, case, passed=(snapshot != old))

    async def propose(_):
        return {"action": "apply", "name": "drift", "edits": [{"op": "append", "content": "New detail."}]}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        result = await store.maintain({"skill_id": "drift"}, propose, permission_mode="acceptEdits",
                                      validation_gate=gate, event_id="resource-drift")
        assert result["status"] == "conflict"
        assert old.path.read_bytes() == old.raw
        assert Path(result["validation_report_ref"]).is_file()
        assert store.history("drift")[-1]["event_id"] == "resource-drift"
        await runtime.close()

    from pathlib import Path

    asyncio.run(run())


def test_rubric_requests_and_rationales_stay_in_validation(tmp_path, monkeypatch):
    _write_skill(tmp_path, "private-judge", description="Judge", body="Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    old = skills.load("private-judge")
    store = EvolutionStore(skills)
    candidate = store.apply("private-judge", [{"op": "append", "content": "Improvement."}],
                            permission_mode="acceptEdits", base_hash=old.content_hash, _prepare_only=True)
    runtime = _offline_runtime(judge_responses=[
        ModelResponse('{"winner":"B","rationale":"PRIVATE_RATIONALE"}', usage=Usage(10, 4)),
        ModelResponse('{"winner":"A","rationale":"PRIVATE_RATIONALE"}', usage=Usage(10, 4)),
    ])
    session = SessionStore(project=tmp_path)
    budget = Budget()
    budget.attach(session)
    gate = SkillValidationGate(runtime, budget, {"cases": [
        {"id": "review", "prompt": "PRIVATE_HOLDOUT", "files": {}, "output_mode": "text", "rubric": "Quality"},
    ]}, session=session)

    async def execute(snapshot, case, context=None):
        return {"hard_failures": 0, "passed": True, "hard_checks": [], "final": snapshot.body, "artifacts": {}}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        try:
            result = await gate.evaluate(old, candidate)
            assert result["approved"] and result["judge_mode"] == "order_swapped_pairwise"
            assert "PRIVATE_RATIONALE" in json.dumps(result)
            assert "PRIVATE_" not in json.dumps(session.records)
        finally:
            session.close()
            await runtime.close()

    asyncio.run(run())


def _fail_next_candidate_snapshot(monkeypatch):
    from weyra import skill_evolution

    original_atomic = skill_evolution.atomic
    failed = False

    def fail_snapshot(path, content, **kwargs):
        nonlocal failed
        if path.name == "1.0.1.md" and not failed:
            failed = True
            raise OSError("candidate snapshot temporarily unavailable")
        return original_atomic(path, content, **kwargs)

    monkeypatch.setattr(skill_evolution, "atomic", fail_snapshot)


@pytest.mark.parametrize("target_source", ("explicit", "used", "pinned"))
def test_retry_recovers_already_published_maintenance_attempt(tmp_path, monkeypatch, target_source):
    _write_skill(tmp_path, "recover", description="Recovery", body="Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    baseline = skills.load("recover")
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"scoped": True, "cases": [
        {"id": "fixed", "skill_id": "recover", "role": "affected", "split": "validation",
         "prompt": "task", "files": {}, "expected_artifacts": {"out": "ok"}},
    ]})
    _fail_next_candidate_snapshot(monkeypatch)

    async def execute(snapshot, case, context=None):
        return _scoped_arm_result(snapshot, case, passed=(snapshot.version == "1.0.1"))

    proposals = 0

    async def propose(_):
        nonlocal proposals
        proposals += 1
        return {"action": "apply", "name": "recover",
                "edits": [{"op": "append", "content": "A revision."}]}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        options = {"event_id": "retry", "permission_mode": "acceptEdits", "validation_gate": gate}
        evidence = {"skill_id": "recover"} if target_source == "explicit" else {
            "used_skill_ids": ["recover"], "used_skill_snapshots": [baseline.identity()],
        }
        if target_source == "pinned":
            options["target_snapshot"] = baseline
        try:
            first = await store.maintain(evidence, propose, **options)
            assert first["status"] == "updated" and first["auxiliary_errors"]
            assert skills.load("recover").version == "1.0.1"
            repeated = await store.maintain(evidence, propose, **options)
            assert repeated["status"] == "updated" and repeated["recovered"]
            assert repeated["attempt_id"] == first["attempt_id"] and proposals == 1
            mismatch = await store.maintain({**evidence, "feedback": "Different evidence."}, propose, **options)
            assert mismatch["status"] == "conflict" and proposals == 1
            if target_source != "explicit":
                deferred = await store.maintain(evidence, propose, **{**options, "event_id": "new"})
                assert deferred["status"] == "deferred" and deferred["reason"] == "stale_target"
                assert proposals == 1
        finally:
            await runtime.close()

    asyncio.run(run())


def test_later_publication_reconciles_the_previous_published_snapshot(tmp_path, monkeypatch):
    _write_skill(tmp_path, "recover", description="Recovery", body="Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    first_store, second_store = EvolutionStore(skills), EvolutionStore(skills)
    _fail_next_candidate_snapshot(monkeypatch)

    def publish(store, event_id, change):
        return store.apply("recover", [{"op": "append", "content": change}], event_id=event_id,
                           base_hash=skills.load("recover").content_hash, permission_mode="acceptEdits")

    first = publish(first_store, "first", "First revision.")
    assert first["status"] == "updated" and first["auxiliary_errors"]
    second = publish(second_store, "second", "Second revision.")
    assert second["status"] == "updated" and second["version"] == "1.0.2"
    first_history = [record for record in second_store.history("recover") if record["event_id"] == "first"]
    assert [record["status"] for record in first_history] == ["prepared", "updated"]
    assert first_history[-1]["recovered"] and first_history[-1]["content_hash"] == first["content_hash"]


def test_recovery_matches_terminal_records_to_the_prepared_attempt(tmp_path, monkeypatch):
    _write_skill(tmp_path, "recover", description="Recovery", body="Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    baseline = skills.load("recover")
    _fail_next_candidate_snapshot(monkeypatch)
    first = store.apply(baseline.name, [{"op": "append", "content": "First revision."}],
                        event_id="same", base_hash=baseline.content_hash, permission_mode="acceptEdits")
    assert first["status"] == "updated" and first["auxiliary_errors"]
    store._record(baseline.name, {"event_id": "same", "attempt_id": "unrelated", "status": "conflict"})
    recovered = EvolutionStore(skills)
    assert [record["status"] for record in recovered.history(baseline.name)] == ["prepared", "conflict", "updated"]


def test_recovery_preserves_complete_records_after_a_torn_utf8_append(tmp_path, monkeypatch):
    _write_skill(tmp_path, "recover", description="Recovery", body="Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    baseline = skills.load("recover")
    _fail_next_candidate_snapshot(monkeypatch)
    result = store.apply(baseline.name, [{"op": "append", "content": "First revision."}],
                         base_hash=baseline.content_hash, permission_mode="acceptEdits")
    assert result["status"] == "updated" and result["auxiliary_errors"]
    (audit,) = store.root.glob("*/provenance.jsonl")
    with audit.open("ab") as output:
        output.write(b'{"reason":"\xe4\xb8')

    restarted = EvolutionStore(skills)
    assert [record["status"] for record in restarted.history(baseline.name)] == ["prepared", "updated"]
    assert restarted.recovery_results[-1]["content_hash"] == result["content_hash"]


def test_maintenance_preserves_new_evidence_after_a_torn_record(tmp_path):
    _write_skill(tmp_path, "recover", description="Recovery", body="Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    evidence_log = store.root / "evidence.jsonl"
    evidence = {"skill_id": "recover", "feedback": "Keep one record."}
    evidence_log.write_bytes(b'{"event_id":"interrupted"')

    async def run():
        async def discard(_):
            return {"action": "discard"}

        options = {"event_id": "bound", "permission_mode": "acceptEdits"}
        first = await store.maintain(evidence, discard, **options)
        assert first["status"] == "discarded"
        assert json.loads(evidence_log.read_bytes().splitlines()[-1])["evidence"] == evidence
        changed = await store.maintain({**evidence, "feedback": "Keep two records."}, discard, **options)
        assert changed["status"] == "conflict"

    asyncio.run(run())


def test_publication_preserves_the_version_archive_after_an_external_edit(tmp_path):
    from pathlib import Path

    _write_skill(tmp_path, "archive", description="Rollback", body="Initial contents.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)

    def apply(content):
        return store.apply("archive", [{"op": "append", "content": content}],
                           base_hash=skills.load("archive").content_hash, authorized=True)

    first = apply("Published instructions.")
    assert first["status"] == "updated"
    archive_path = Path(first["snapshot_path"])
    published = skills.load("archive")
    published.path.write_bytes(published.raw.replace(b"Published instructions.", b"Externally edited instructions."))
    edited_base = skills.load("archive")

    second = apply("Follow-up instructions.")
    assert second["status"] == "updated" and second["version"] == "1.0.2"
    assert archive_path.read_bytes() == published.raw
    edited_base_path = Path(second["base_snapshot_path"])
    assert edited_base_path != archive_path and edited_base_path.read_bytes() == edited_base.raw
    assert second["base_hash"] == edited_base.content_hash

    rollback = store.rollback("archive", "1.0.1", authorized=True)
    assert rollback["status"] == "updated"
    assert skills.load("archive").body == published.body


def test_publication_refuses_to_replace_an_existing_archive_version(tmp_path):
    from pathlib import Path

    _write_skill(tmp_path, "archive", description="Rollback", body="Initial contents.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    baseline = skills.load("archive")
    first = store.apply("archive", [{"op": "append", "content": "Published instructions."}],
                        base_hash=baseline.content_hash, authorized=True)
    assert first["status"] == "updated"
    original_archive = skills.load("archive").raw
    baseline.path.write_bytes(baseline.raw)

    second = store.apply("archive", [{"op": "append", "content": "Different instructions."}],
                         base_hash=baseline.content_hash, authorized=True)
    assert second["status"] == "rejected" and "already archived" in second["reason"]
    assert baseline.path.read_bytes() == baseline.raw
    assert Path(first["snapshot_path"]).read_bytes() == original_archive


@pytest.mark.parametrize("archive_field, version", (("snapshot_path", "1.0.1"), ("base_snapshot_path", "1.0.0")))
def test_rollback_rejects_a_modified_version_archive(tmp_path, archive_field, version):
    from pathlib import Path

    _write_skill(tmp_path, "archive", description="Rollback", body="Initial contents.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    update = store.apply("archive", [{"op": "append", "content": "Published instructions."}],
                         base_hash=skills.load("archive").content_hash, authorized=True)
    assert update["status"] == "updated"
    modified = Path(update[archive_field])
    modified.write_bytes(modified.read_bytes().replace(b"Initial contents.", b"Changed archived contents."))
    published = skills.load("archive")

    result = store.rollback("archive", version, authorized=True)
    assert result["status"] == "rejected" and "digest" in result["reason"]
    assert skills.load("archive").raw == published.raw


def test_rollback_can_use_an_untouched_legacy_archive(tmp_path):
    from hashlib import sha256

    _write_skill(tmp_path, "archive", description="Rollback", body="Initial contents.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    baseline = skills.load("archive")
    key = sha256((str(baseline.path) + "\0" + baseline.name).encode()).hexdigest()
    old_folder = tmp_path / ".weyra" / "evolution" / key
    old_folder.mkdir(parents=True)
    old_snapshot = old_folder / "1.0.0.md"
    old_snapshot.write_bytes(baseline.raw.replace(b"\n", b"\r\n"))
    (old_folder / "provenance.jsonl").write_text(json.dumps({
        "status": "updated", "version": "1.0.0", "snapshot_hash": baseline.content_hash,
    }) + "\n", encoding="utf-8")
    baseline.path.write_bytes(baseline.raw.replace(b"1.0.0", b"1.0.1").replace(b"Initial contents.", b"New contents."))

    result = EvolutionStore(skills).rollback("archive", "1.0.0", authorized=True)
    assert result["status"] == "updated" and result["version"] == "1.0.2"
    assert skills.load("archive").body == baseline.body


def _scoped_case(case_id, skill_id, *, role="affected", split="validation", **extra):
    return {
        "id": case_id,
        "skill_id": skill_id,
        "role": role,
        "split": split,
        "prompt": case_id,
        "files": {},
        "expected_artifacts": {"out.txt": "correct"},
        **extra,
    }


def test_scoped_gate_freezes_only_target_validation_cases(tmp_path):
    runtime = _offline_runtime()
    cases = [
        _scoped_case("writing", "writer"),
        _scoped_case("code", "coding"),
        _scoped_case("development", "writer", split="development"),
    ]
    gate = SkillValidationGate(runtime, Budget(), {"cases": cases})
    first = gate.resolve_plan("writer")
    second = gate.resolve_plan("coding")
    first.cases[0]["prompt"] = "mutated"
    assert first.cases == [cases[0]]
    assert second.cases == [cases[1]]
    assert first.version != second.version
    assert not gate.resolve_plan("unknown").cases
    asyncio.run(runtime.close())


def test_scoped_maintenance_defers_before_proposing_for_missing_cases(tmp_path):
    _write_skill(tmp_path, "writer", description="Writing", body="Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"cases": [_scoped_case("coding", "coding")]})

    async def propose(_):
        pytest.fail("The optimizer must not run without matching validation")

    async def run():
        try:
            result = await store.maintain(
                {"skill_id": old.name}, propose, validation_gate=gate, permission_mode="acceptEdits"
            )
            assert (result["status"], result["reason"]) == ("deferred", "no_matching_validation_cases")
            assert store.skills.load(old.name) == old
        finally:
            await runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("old_passed", "candidate_passed", "valid_attribution", "expected_reason"),
    [
        ((True, False), (False, True), True, "hard_failure_regression"),
        ((True, True), (True, True), False, "insufficient_attributed_evidence"),
        ((False, False), (True, True), True, "approved"),
    ],
)
def test_scoped_gate_requires_real_gain_without_any_case_regression(
    tmp_path, monkeypatch, old_passed, candidate_passed, valid_attribution, expected_reason
):
    _write_skill(tmp_path, "writer", description="Writing", body="Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    candidate = store.apply(
        old.name, [{"op": "append", "content": "Candidate."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"cases": [
        _scoped_case("first", "writer"), _scoped_case("second", "writer"),
        _scoped_case("unrelated", "other"),
    ]})

    async def execute(snapshot, case, context=None):
        assert case["id"] != "unrelated"
        index = int(case["id"] == "second")
        passed = (old_passed if snapshot == old else candidate_passed)[index]
        return {
            "passed": passed, "hard_checks": [], "hard_failures": 0,
            "final": "", "artifacts": {}, "attribution_valid": valid_attribution or snapshot != old,
        }

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        try:
            result = await gate.evaluate(old, candidate)
            assert result["reason"] == expected_reason
            assert result["approved"] is (expected_reason == "approved")
        finally:
            await runtime.close()

    asyncio.run(run())


def test_scoped_migration_and_deterministic_oracle_require_real_assertions():
    from weyra.skill_judge import _manifest_cases

    case = _scoped_case("placeholder", "writer", expected_artifacts={}, deterministic_only=True,
                        hard_constraints={"required_output_paths": ["out.txt"]})
    with pytest.raises(ValueError, match="placeholder.*business"):
        _manifest_cases({"cases": [case]}, require_scoped=True)

    legacy = {key: value for key, value in case.items() if key not in {"skill_id", "role", "split"}}
    with pytest.raises(ValueError, match="placeholder.*skill_id"):
        _manifest_cases({"cases": [legacy]}, require_scoped=True)


@pytest.mark.parametrize("tamper", ["omit", "role", "window", "totals"])
def test_publication_rechecks_frozen_window_rows(tmp_path, monkeypatch, tamper):
    _write_skill(tmp_path, "writer", description="Writing", body="Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    runtime = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), {"cases": [
        _scoped_case("first", "writer"), _scoped_case("second", "writer"),
    ]})
    original_evaluate = gate.evaluate

    async def execute(snapshot, case, context=None):
        return {
            "passed": snapshot != old, "hard_checks": [], "hard_failures": 0,
            "final": "", "artifacts": {}, "attribution_valid": True,
        }

    async def evaluate(*args, **kwargs):
        report = await original_evaluate(*args, **kwargs)
        assert report["approved"]
        if tamper == "omit":
            report["per_case"].pop()
        elif tamper == "role":
            report["per_case"][0]["role"] = "protected"
        elif tamper == "window":
            report["manifest_hash"] = "a" * 64
        else:
            report["candidate"]["successes"] = 99
        return report

    async def propose(_):
        return {"action": "apply", "name": "writer",
                "edits": [{"op": "append", "content": "Candidate."}]}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", execute)
        monkeypatch.setattr(gate, "evaluate", evaluate)
        try:
            result = await store.maintain(
                {"skill_id": old.name}, propose, validation_gate=gate, permission_mode="acceptEdits"
            )
            assert result["status"] == "conflict"
            assert store.skills.load(old.name) == old
        finally:
            await runtime.close()

    asyncio.run(run())
