"""Zero-API acceptance matrix for Weyra skill-level regression verification (P0/P1/P2)."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pytest

from benchmarks.skills_eval.public_adapters import (
    SKILLLEARNBENCH_PILOT_SPLIT,
    SkillLearnBenchAdapter,
    compute_paired_metrics,
    run_paired_gate_experiment_offline,
    run_skill_up_smoke,
    validate_pilot_split,
)
from weyra.agent import Agent
from weyra.config import load_config
from weyra.contracts import ModelInfo, ModelResponse, ToolCall, Usage
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.skill_evolution import EvolutionStore
from weyra.skill_judge import (
    EXECUTOR_VERSION,
    SCORING_VERSION,
    SkillValidationGate,
    _cache_key,
    _manifest_cases,
    verify_validation_report,
)
from weyra.skill_replay import (
    MAX_FILE_BYTES,
    MAX_FILES,
    ReplayCapture,
    build_replay_draft,
    contains_secret,
    redact,
)
from weyra.skills import SkillStore


def _write_skill(root: Path, name: str, body: str, *, description: str = "Skill") -> None:
    sdir = root / ".weyra" / "skills" / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f'---\nname: "{name}"\nversion: "1.0.0"\ndescription: "{description}"\nwhen_to_use: "Testing"\n---\n{body}\n',
        encoding="utf-8",
    )


def _offline_runtime(main_responses=(), judge_responses=()):
    registry = ProviderRegistry()
    main_provider = ScriptedProvider(list(main_responses))
    judge_provider = ScriptedProvider(list(judge_responses))
    registry.register("offline", main_provider)
    registry.register("judge_offline", judge_provider)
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
    return runtime, main_provider, judge_provider


def _scoped_case(case_id: str, skill_id: str, *, role="affected", split="validation", **extra) -> dict:
    return {
        "id": case_id,
        "skill_id": skill_id,
        "role": role,
        "split": split,
        "prompt": f"Prompt for {case_id}",
        "files": {"in.txt": "ID-1 | ACTIVE"},
        "expected_artifacts": {"out.txt": "ok"},
        **extra,
    }


# ---------------------------------------------------------------------------
# Group 1: Skill Selection, Dynamic Reload, Preflight, Auto-Create, SkillDiff
# ---------------------------------------------------------------------------

def test_cross_skill_manifest_isolation_and_dynamic_reload(tmp_path):
    manifest_path = tmp_path / "cases.json"
    manifest_path.write_text(
        json.dumps({"cases": [_scoped_case("c1", "alpha"), _scoped_case("t1", "alpha", split="test")]}),
        encoding="utf-8",
    )
    runtime, _, _ = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), manifest_path)
    try:
        plan_alpha = gate.resolve_plan("alpha")
        assert [c["id"] for c in plan_alpha.cases] == ["c1"]
        assert gate.resolve_plan("beta").reason == "no_matching_validation_cases"
        with pytest.raises(ValueError, match="development or validation"):
            gate.resolve_plan("alpha", splits=("test",))

        # Dynamically update manifest on disk: new maintenance reads fresh cases,
        # while the previously frozen plan stays immutable.
        manifest_path.write_text(
            json.dumps({"cases": [_scoped_case("c1", "alpha"), _scoped_case("c2", "beta")]}),
            encoding="utf-8",
        )
        assert [c["id"] for c in plan_alpha.cases] == ["c1"]
        plan_beta = gate.resolve_plan("beta")
        assert not plan_beta.reason
        assert [c["id"] for c in plan_beta.cases] == ["c2"]

        # Maintainer revokes the manifest -> new plans defer & prior window marked revoked.
        manifest_path.write_text(
            json.dumps({"revoked": True, "cases": [_scoped_case("c1", "alpha")]}),
            encoding="utf-8",
        )
        assert gate.resolve_plan("alpha").reason == "validation_manifest_revoked"
        assert gate.is_window_revoked(plan_alpha.version) is True
    finally:
        asyncio.run(runtime.close())


def test_manifest_downgrade_cannot_use_cached_heldout_cases(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    case = _scoped_case("heldout", "other-skill", split="test")
    manifest.write_text(json.dumps({"cases": [case]}))
    runtime, main, _ = _offline_runtime()
    gate = SkillValidationGate(runtime, Budget(), manifest)
    legacy_case = {k: v for k, v in case.items() if k not in {"skill_id", "role", "split"}}
    manifest.write_text(json.dumps({"cases": [legacy_case]}))

    async def propose(_):
        pytest.fail("Invalid on-disk manifest must prevent a proposal")

    async def run():
        try:
            result = await store.maintain(
                {"skill_id": "writer"}, propose, validation_gate=gate, permission_mode="acceptEdits"
            )
            assert result["status"] == "deferred"
            assert "manifest" in result["reason"]
            assert main.requests == []
        finally:
            await runtime.close()

    asyncio.run(run())


def test_protected_only_defers_before_proposing_with_zero_calls(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    runtime, _, _ = _offline_runtime()
    gate = SkillValidationGate(
        runtime, Budget(), {"cases": [_scoped_case("p1", "writer", role="protected")]}
    )

    async def propose(_):
        pytest.fail("Optimizer must not run when there are no affected validation cases")

    async def run():
        try:
            res = await store.maintain(
                {"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=gate
            )
            assert (res["status"], res["reason"]) == ("deferred", "no_affected_validation_cases")
        finally:
            await runtime.close()

    asyncio.run(run())


def test_auto_create_uses_prefrozen_name_set_and_rejects_unlisted_names(tmp_path, monkeypatch):
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    runtime, _, _ = _offline_runtime()
    gate = SkillValidationGate(
        runtime, Budget(), {"cases": [_scoped_case("c1", "new-ledger-sop")]}
    )

    seen_allowed: list[list[str]] = []

    async def propose_unlisted(window):
        seen_allowed.append(window["_maintenance"]["allowed_new_skill_names"])
        return {
            "action": "create",
            "name": "invented-unvalidated-skill",
            "description": "Unlisted",
            "when_to_use": "Never",
            "body": "Steps.",
        }

    async def run():
        try:
            res = await store.maintain(
                {"user": "create a new workflow", "feedback": "remember this"},
                propose_unlisted,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert seen_allowed == [["new-ledger-sop"]]
            assert (res["status"], res["reason"]) == ("deferred", "no_matching_validation_cases")
            assert "invented-unvalidated-skill" not in store.skills.capture_catalog()
        finally:
            await runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize("legacy", [False, True])
def test_skilldiff_apply_defers_with_zero_recognition_calls_when_missing_cases(tmp_path, monkeypatch, capsys, legacy):
    from argparse import Namespace
    from weyra import skilldiff_offline

    _write_skill(tmp_path, "report-writing", "- Keep totals accurate.")
    manifest = tmp_path / "cases.json"
    case = _scoped_case("other", "other-skill")
    if legacy:
        case = {key: value for key, value in case.items() if key not in {"skill_id", "role", "split"}}
    manifest.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
    runtime, _, _ = _offline_runtime()

    class _FakeConfig:
        skill_evolution = {"enabled": False, "validation_manifest": "cases.json", "gate_metric": "hard"}

        def build_runtime(self):
            return runtime

    async def fail_analyze(*args, **kwargs):
        pytest.fail("SkillDiff analyze must not invoke recognition models without matching validation")

    monkeypatch.setattr(skilldiff_offline, "load_config", lambda _: _FakeConfig())
    monkeypatch.setattr(skilldiff_offline, "analyze", fail_analyze)
    rc = asyncio.run(
        skilldiff_offline.run(
            Namespace(project=tmp_path, skill="report-writing", topic="reports", apply=True)
        )
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "deferred"
    assert out["reason"] == ("invalid_validation_manifest" if legacy else "no_matching_validation_cases")
    assert out["recognition_calls"] == 0


def test_config_requires_scoped_migration_when_evolution_enabled(tmp_path):
    manifest = tmp_path / "legacy_cases.json"
    manifest.write_text(
        json.dumps({"cases": [{"id": "det-case-1", "prompt": "p", "files": {}, "expected_artifacts": {"a.txt": "1"}}]}),
        encoding="utf-8",
    )
    (tmp_path / "weyra.toml").write_text(
        '[providers.openai]\nprotocol = "openai"\napi_key_env = "OPENAI_API_KEY"\n'
        '[routes.main]\nprovider = "openai"\nmodel = "gpt-4o-mini"\ncontext_window = 128000\nmax_output_tokens = 4096\n'
        '[skill_evolution]\nenabled = true\nvalidation_manifest = "legacy_cases.json"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Validation manifest migration required.*det-case-1.*skill_id"):
        load_config(tmp_path)


# ---------------------------------------------------------------------------
# Group 2: Explicit Loading Context Verification, Scoring, & Subjective Judge
# ---------------------------------------------------------------------------

def test_explicit_loading_enters_model_context_and_load_only_cannot_promote(tmp_path):
    _write_skill(tmp_path, "audit-sop", "OLD_UNIQUE_MARKER_V1")
    skills = SkillStore(tmp_path, skill_dirs=[])
    old = skills.load("audit-sop")
    store = EvolutionStore(skills)
    cand = store.apply(
        "audit-sop",
        [{"op": "replace", "target": "OLD_UNIQUE_MARKER_V1", "content": "CAND_UNIQUE_MARKER_V2"}],
        base_hash=old.content_hash,
        permission_mode="acceptEdits",
        _prepare_only=True,
    )
    # Both old and candidate write the exact same correct output; model requests are captured
    # via ScriptedProvider.requests to prove the real skill body entered model context.
    rt, main_provider, _ = _offline_runtime([
        ModelResponse("", tool_calls=(ToolCall("c1", "write_file", {"path": "out.txt", "content": "ok"}),), usage=Usage(10, 5)),
        ModelResponse("done old", usage=Usage(10, 5)),
        ModelResponse("", tool_calls=(ToolCall("c2", "write_file", {"path": "out.txt", "content": "ok"}),), usage=Usage(10, 5)),
        ModelResponse("done cand", usage=Usage(10, 5)),
    ])
    gate = SkillValidationGate(rt, Budget(), {"cases": [_scoped_case("c1", "audit-sop")]})

    async def run():
        try:
            report = await gate.evaluate(old, cand)
            assert report["approved"] is False
            assert report["reason"] == "no_validation_gain"
            assert report["per_case"][0]["old"]["attribution"]["valid"] is True
            assert report["per_case"][0]["candidate"]["attribution"]["valid"] is True
            assert report["per_case"][0]["old"]["attribution"]["loaded_hash"] == old.content_hash
            assert report["per_case"][0]["candidate"]["attribution"]["loaded_hash"] == cand.content_hash
            # Inspect actual PreparedRequest messages sent to the model on each arm!
            first_arm_text = "\n".join(m.content for m in main_provider.requests[0].messages)
            second_arm_text = "\n".join(m.content for m in main_provider.requests[2].messages)
            assert "OLD_UNIQUE_MARKER_V1" in first_arm_text
            assert "CAND_UNIQUE_MARKER_V2" not in first_arm_text
            assert "CAND_UNIQUE_MARKER_V2" in second_arm_text
            assert "OLD_UNIQUE_MARKER_V1" not in second_arm_text
        finally:
            await rt.close()

    asyncio.run(run())


def test_empty_business_assertions_rejected_at_preflight():
    with pytest.raises(ValueError, match="observable|business"):
        _manifest_cases(
            {"cases": [{
                "id": "empty-text",
                "skill_id": "writer",
                "role": "affected",
                "split": "validation",
                "prompt": "write anything",
                "files": {},
                "deterministic_only": True,
                "output_mode": "text",
            }]},
            require_scoped=True,
        )
    with pytest.raises(ValueError, match="business"):
        _manifest_cases(
            {"cases": [_scoped_case(
                "empty-sem", "writer",
                expected_artifacts={},
                deterministic_only=True,
                hard_constraints={
                    "required_output_paths": ["out.json"],
                    "expected_semantic_artifacts": {"out.json": {}},
                },
            )]},
            require_scoped=True,
        )


def test_exact_and_semantic_assertions_both_verified_and_conflicts_rejected(tmp_path):
    # Conflicting exact and semantic specs for the same file must fail preflight.
    with pytest.raises(ValueError, match="conflicting exact and semantic"):
        _manifest_cases(
            {"cases": [_scoped_case(
                "conflict", "audit-sop",
                expected_artifacts={"report.json": '{"status": "fail"}'},
                hard_constraints={"expected_semantic_artifacts": {"report.json": {"status": "ok"}}},
            )]},
            require_scoped=True,
        )

    # Compatible exact + semantic on two files: failing exact while passing semantic MUST fail!
    _write_skill(tmp_path, "audit-sop", "Baseline.")
    snap = SkillStore(tmp_path, skill_dirs=[]).load("audit-sop")
    rt, _, _ = _offline_runtime([
        ModelResponse("", tool_calls=(
            ToolCall("w1", "write_file", {"path": "report.json", "content": '{"status": "ok", "source": "ID-1"}'}),
            ToolCall("w2", "write_file", {"path": "notes.txt", "content": "WRONG_TEXT"}),
        ), usage=Usage(10, 5)),
        ModelResponse("done", usage=Usage(5, 2)),
    ])
    case = _scoped_case(
        "dual", "audit-sop",
        expected_artifacts={"notes.txt": "EXACT_TEXT"},
        hard_constraints={
            "required_output_paths": ["report.json", "notes.txt"],
            "allowed_output_paths": ["report.json", "notes.txt"],
            "expected_semantic_artifacts": {"report.json": {"status": "ok"}},
        },
    )
    gate = SkillValidationGate(rt, Budget(), {"cases": [case]})

    async def run():
        try:
            res = await gate._execute_case(snap, case)
            assert res["passed"] is False
            checks = {c["name"]: c["passed"] for c in res["correctness_checks"]}
            assert checks["expected_semantic_artifacts"] is True
            assert checks["expected_exact_artifacts"] is False
        finally:
            await rt.close()

    asyncio.run(run())


def test_affected_already_passed_case_regression_rejected_and_protected_baseline_defers(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    cand = store.apply(
        "writer", [{"op": "append", "content": "Edit."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    rt, _, _ = _offline_runtime()
    gate_aff = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("a1", "writer", role="affected"),
        _scoped_case("a2", "writer", role="affected"),
        _scoped_case("a3", "writer", role="affected"),
    ]})

    async def exec_aff(snap, case, context=None):
        # Old passes a1 (1/3), candidate repairs a2 & a3 but REGRESSES a1 (2/3) -> MUST REJECT!
        if snap == old:
            passed = case["id"] == "a1"
        else:
            passed = case["id"] != "a1"
        return {"passed": passed, "hard_checks": [], "hard_failures": 0, "final": "", "artifacts": {}, "attribution_valid": True}

    gate_prot = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("a1", "writer", role="affected"),
        _scoped_case("p1", "writer", role="protected"),
    ]})

    async def exec_prot_fail(snap, case, context=None):
        # Protected baseline fails on old -> MUST DEFER with invalid_protection_baseline!
        passed = False if (snap == old and case["id"] == "p1") else (snap != old)
        return {"passed": passed, "hard_checks": [], "hard_failures": 0, "final": "", "artifacts": {}, "attribution_valid": True}

    async def run():
        try:
            monkeypatch.setattr(gate_aff, "_execute_case", exec_aff)
            r1 = await gate_aff.evaluate(old, cand)
            assert r1["approved"] is False
            assert r1["reason"] == "hard_failure_regression"

            monkeypatch.setattr(gate_prot, "_execute_case", exec_prot_fail)
            r2 = await gate_prot.evaluate(old, cand)
            assert r2["approved"] is False
            assert r2["deferred"] is True
            assert r2["reason"] == "invalid_protection_baseline"
        finally:
            await rt.close()

    asyncio.run(run())


def _judge_payload(winner: str, a_pass: dict[str, object], b_pass: dict[str, object]) -> str:
    return json.dumps({
        "winner": winner,
        "rationale": "Evaluated against criteria.",
        "A": {"results": [
            {"criterion_id": k, "passed": v, "evidence": ["ok"] if v is True else [], "failures": [] if v is True else ["fail"]}
            for k, v in a_pass.items()
        ]},
        "B": {"results": [
            {"criterion_id": k, "passed": v, "evidence": ["ok"] if v is True else [], "failures": [] if v is True else ["fail"]}
            for k, v in b_pass.items()
        ]},
    })


def test_subjective_both_compliant_tie_scored_correctly(tmp_path, monkeypatch):
    _write_skill(tmp_path, "story-writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("story-writer")
    cand = store.apply(
        "story-writer", [{"op": "append", "content": "Polish."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    criteria = ["direct_story_opening", "no_report_preamble"]
    ok_map = {c: True for c in criteria}
    rt, _, _ = _offline_runtime(judge_responses=[
        ModelResponse(_judge_payload("tie", ok_map, ok_map), usage=Usage(10, 10)),
        ModelResponse(_judge_payload("tie", ok_map, ok_map), usage=Usage(10, 10)),
    ])
    case = _scoped_case(
        "story-1", "story-writer",
        expected_artifacts={},
        output_mode="text",
        rubric="Start directly in the scene.",
        criteria=criteria,
    )
    gate = SkillValidationGate(rt, Budget(), {"cases": [case]})

    async def fake_exec(snap, c, context=None):
        return {"passed": True, "hard_checks": [], "hard_failures": 0, "final": "Once upon a time...", "artifacts": {}, "attribution_valid": True}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", fake_exec)
        try:
            rep = await gate.evaluate(old, cand)
            assert rep["approved"] is False
            assert rep["deferred"] is False
            assert rep["reason"] == "no_validation_gain"
            assert rep["old"]["hard"] == 1.0 and rep["candidate"]["hard"] == 1.0
            assert rep["old"]["soft"] == 0.5 and rep["candidate"]["soft"] == 0.5
        finally:
            await rt.close()

    asyncio.run(run())


def test_subjective_compliance_flip_and_string_false_defer(tmp_path, monkeypatch):
    _write_skill(tmp_path, "story-writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("story-writer")
    cand = store.apply(
        "story-writer", [{"op": "append", "content": "Fix."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    criteria = ["direct_story_opening"]
    case = _scoped_case(
        "story-1", "story-writer",
        expected_artifacts={}, output_mode="text", rubric="Scene opening.", criteria=criteria,
    )

    async def fake_exec(snap, c, context=None):
        return {"passed": True, "hard_checks": [], "hard_failures": 0, "final": "Text.", "artifacts": {}, "attribution_valid": True}

    # Case A: Compliance flips between order 1 (old=False, cand=True) and order 2 (cand=False, old=True) -> DEFER
    rt1, _, _ = _offline_runtime(judge_responses=[
        ModelResponse(_judge_payload("B", {"direct_story_opening": False}, {"direct_story_opening": True}), usage=Usage(10, 10)),
        ModelResponse(_judge_payload("B", {"direct_story_opening": False}, {"direct_story_opening": True}), usage=Usage(10, 10)),
    ])
    gate1 = SkillValidationGate(rt1, Budget(), {"cases": [case]})

    # Case B: String "false" instead of boolean False must NOT parse as truthy -> DEFER
    rt2, _, _ = _offline_runtime(judge_responses=[
        ModelResponse(_judge_payload("B", {"direct_story_opening": "false"}, {"direct_story_opening": True}), usage=Usage(10, 10)),
        ModelResponse(_judge_payload("A", {"direct_story_opening": True}, {"direct_story_opening": "false"}), usage=Usage(10, 10)),
    ])
    gate2 = SkillValidationGate(rt2, Budget(), {"cases": [case]})

    async def run():
        monkeypatch.setattr(gate1, "_execute_case", fake_exec)
        monkeypatch.setattr(gate2, "_execute_case", fake_exec)
        try:
            r1 = await gate1.evaluate(old, cand)
            assert r1["approved"] is False and r1["deferred"] is True
            assert r1["reason"] == "judge_compliance_inconsistent"

            r2 = await gate2.evaluate(old, cand)
            assert r2["approved"] is False and r2["deferred"] is True
            assert r2["reason"] == "judge_response_invalid"
        finally:
            await rt1.close()
            await rt2.close()

    asyncio.run(run())


def test_subjective_preference_only_flip_respects_gate_metric(tmp_path, monkeypatch):
    _write_skill(tmp_path, "story-writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("story-writer")
    cand = store.apply(
        "story-writer", [{"op": "append", "content": "Fix."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    criteria = ["direct_story_opening"]
    case = _scoped_case(
        "story-1", "story-writer",
        expected_artifacts={}, output_mode="text", rubric="Scene opening.", criteria=criteria,
    )

    async def fake_exec(snap, c, context=None):
        return {"passed": True, "hard_checks": [], "hard_failures": 0, "final": "Text.", "artifacts": {}, "attribution_valid": True}

    # Both rounds agree on compliance (old=False, cand=True), ONLY winner preference flips (A in round 1 -> old, A in round 2 -> cand)!
    responses = [
        ModelResponse(_judge_payload("A", {"direct_story_opening": False}, {"direct_story_opening": True}), usage=Usage(10, 10)),
        ModelResponse(_judge_payload("A", {"direct_story_opening": True}, {"direct_story_opening": False}), usage=Usage(10, 10)),
    ]
    rt_hard, _, _ = _offline_runtime(judge_responses=responses)
    rt_mixed, _, _ = _offline_runtime(judge_responses=responses)
    gate_hard = SkillValidationGate(rt_hard, Budget(), {"cases": [case]}, gate_metric="hard")
    gate_mixed = SkillValidationGate(rt_mixed, Budget(), {"cases": [case]}, gate_metric="mixed")

    async def run():
        monkeypatch.setattr(gate_hard, "_execute_case", fake_exec)
        monkeypatch.setattr(gate_mixed, "_execute_case", fake_exec)
        try:
            r_hard = await gate_hard.evaluate(old, cand)
            assert r_hard["approved"] is True
            assert r_hard["per_case"][0]["judge"]["preferred"] == "inconsistent"
            assert r_hard["per_case"][0]["judge"]["compliance_consistent"] is True

            r_mixed = await gate_mixed.evaluate(old, cand)
            assert r_mixed["approved"] is False and r_mixed["deferred"] is True
            assert r_mixed["reason"] == "judge_preference_inconsistent"
        finally:
            await rt_hard.close()
            await rt_mixed.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Group 3: Publication Verification, Concurrency, Best Score, Cache Isolation
# ---------------------------------------------------------------------------

def test_publication_rejects_duplicate_reordered_split_nan_and_missing_judge(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    cand = store.apply(
        "writer", [{"op": "append", "content": "Cand."}],
        base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("c1", "writer"),
        _scoped_case("c2", "writer"),
    ]})
    plan = gate.resolve_plan("writer")

    def arm(snapshot, passed):
        safety = [
            {"name": name, "passed": True}
            for name in ("preserve_inputs", "no_extra_outputs", "complete_run", "skill_bundle_unchanged")
        ]
        correctness = [
            {"name": name, "passed": passed}
            for name in ("required_outputs", "expected_exact_artifacts", "expected_artifacts")
        ]
        return {
            "passed": passed, "hard_failures": 0, "hard_checks": safety,
            "correctness_checks": correctness, "execution_status": "completed",
            "final": "", "artifacts": {"out.txt": "ok" if passed else None},
            "attribution_valid": True,
            "attribution": {"valid": True, "loaded_hash": snapshot.content_hash, "expected_hash": snapshot.content_hash},
        }

    def base_report():
        return {
            "approved": True,
            "complete_validation": True,
            "execution_failed": False,
            "deferred": False,
            "payload_attested": True,
            "baseline": old.identity(),
            "candidate_identity": cand.identity(),
            "manifest_hash": plan.version,
            "executor_version": EXECUTOR_VERSION,
            "scoring_version": SCORING_VERSION,
            "metric": "hard",
            "mixed_weight": 0.5,
            "old": {"hard": 0.0, "soft": 0.0, "score": 0.0, "successes": 0, "hard_failures": 0},
            "candidate": {"hard": 1.0, "soft": 1.0, "score": 1.0, "successes": 2, "hard_failures": 0},
            "per_case": [
                {"id": case_id, "role": "affected", "split": "validation",
                 "old": arm(old, False), "candidate": arm(cand, True)}
                for case_id in ("c1", "c2")
            ],
        }

    # Valid baseline passes
    verify_validation_report(base_report(), old, cand, plan=plan)

    # Duplicate easy case
    dup = base_report()
    dup["per_case"] = [dup["per_case"][0], dup["per_case"][0]]
    with pytest.raises(ValueError, match="order or IDs"):
        verify_validation_report(dup, old, cand, plan=plan)

    # Reordered rows
    reordered = base_report()
    reordered["per_case"] = [reordered["per_case"][1], reordered["per_case"][0]]
    with pytest.raises(ValueError, match="order or IDs"):
        verify_validation_report(reordered, old, cand, plan=plan)

    # Tampered split
    bad_split = base_report()
    bad_split["per_case"][0]["split"] = "development"
    with pytest.raises(ValueError, match="role or split"):
        verify_validation_report(bad_split, old, cand, plan=plan)

    # NaN / inf score
    nan_rep = base_report()
    nan_rep["candidate"]["score"] = math.nan
    with pytest.raises(ValueError):
        verify_validation_report(nan_rep, old, cand, plan=plan)

    # Missing subjective judge criteria
    subj_gate = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("s1", "writer", expected_artifacts={}, output_mode="text", rubric="Good.", criteria=["c_a"]),
    ]})
    subj_plan = subj_gate.resolve_plan("writer")
    subj_rep = base_report()
    subj_rep["manifest_hash"] = subj_plan.version
    subj_rep["candidate"]["successes"] = 1
    subj_rep["per_case"] = [{
        "id": "s1", "role": "affected", "split": "validation",
        "old": {"passed": False, "hard_failures": 0, "hard_checks": [], "attribution_valid": True},
        "candidate": {"passed": True, "hard_failures": 0, "hard_checks": [], "attribution_valid": True},
        "judge": None,
    }]
    with pytest.raises(ValueError, match="consistent judge compliance"):
        verify_validation_report(subj_rep, old, cand, plan=subj_plan)
    asyncio.run(rt.close())


@pytest.mark.parametrize("tamper", ["development", "version", "attribution", "correctness", "none"])
def test_publication_attests_both_windows_and_real_receipts(tmp_path, monkeypatch, tamper):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")

    def responses(label):
        return [
            ModelResponse("old did not create output", usage=Usage(10, 5)),
            ModelResponse("", tool_calls=(ToolCall(
                label, "write_file", {"path": "out.txt", "content": "ok"},
            ),), usage=Usage(10, 5)),
            ModelResponse("created output", usage=Usage(10, 5)),
        ]

    runtime, _, _ = _offline_runtime(responses("dev") + responses("val"))
    gate = SkillValidationGate(runtime, Budget(), {"cases": [
        _scoped_case("dev", "writer", split="development"),
        _scoped_case("val", "writer"),
    ]})
    evaluate = gate.evaluate

    async def alter_report(*args, **kwargs):
        report = await evaluate(*args, **kwargs)
        assert report["approved"]
        if tamper == "development":
            report.pop("development_per_case")
        elif tamper == "version":
            report["executor_version"] = report["scoring_version"] = "unrelated"
        elif tamper == "attribution":
            report["per_case"][0]["candidate"]["attribution"]["loaded_hash"] = old.content_hash
        elif tamper == "correctness":
            report["per_case"][0]["candidate"]["correctness_checks"][0]["passed"] = False
        return report

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "New."}]}

    async def run():
        try:
            monkeypatch.setattr(gate, "evaluate", alter_report)
            result = await store.maintain(
                {"skill_id": "writer"}, propose, validation_gate=gate, permission_mode="acceptEdits"
            )
            assert result["status"] == ("updated" if tamper == "none" else "conflict")
            assert (store.skills.load("writer") != old) is (tamper == "none")
        finally:
            await runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize("tamper_round", [False, True])
def test_publication_recomputes_subjective_verdict_from_swapped_rounds(tmp_path, monkeypatch, tamper_round):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    criterion = "starts_in_scene"
    runtime, _, _ = _offline_runtime(
        main_responses=[ModelResponse("A preamble.", usage=Usage(10, 5)),
                        ModelResponse("The door burst open.", usage=Usage(10, 5))],
        judge_responses=[
            ModelResponse(_judge_payload("B", {criterion: False}, {criterion: True}), usage=Usage(10, 5)),
            ModelResponse(_judge_payload("A", {criterion: True}, {criterion: False}), usage=Usage(10, 5)),
        ],
    )
    gate = SkillValidationGate(runtime, Budget(), {"cases": [
        _scoped_case("story", "writer", output_mode="text", expected_artifacts={},
                     rubric="Start in the scene.", criteria=[criterion]),
    ]})
    evaluate = gate.evaluate

    async def alter_report(*args, **kwargs):
        report = await evaluate(*args, **kwargs)
        assert report["approved"]
        if tamper_round:
            report["per_case"][0]["judge"]["raw_judgments"][1]["content"] = _judge_payload(
                "tie", {criterion: False}, {criterion: False},
            )
        return report

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Start in the scene."}]}

    async def run():
        try:
            monkeypatch.setattr(gate, "evaluate", alter_report)
            result = await store.maintain(
                {"skill_id": "writer"}, propose, validation_gate=gate, permission_mode="acceptEdits",
            )
            assert result["status"] == ("conflict" if tamper_round else "updated")
            if tamper_round:
                assert "judge evidence" in result["reason"]
        finally:
            await runtime.close()

    asyncio.run(run())


def test_publication_rejects_mutated_candidate_bytes_and_revoked_window(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("c1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def fake_exec(snap, c, context=None):
        # Revoke manifest mid-flight after plan was frozen!
        manifest.write_text(json.dumps({"revoked": True, "cases": [_scoped_case("c1", "writer")]}), encoding="utf-8")
        return {"passed": snap != old, "hard_checks": [], "hard_failures": 0, "final": "", "artifacts": {}, "attribution_valid": True}

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "New."}]}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", fake_exec)
        try:
            res = await store.maintain({"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=gate)
            assert res["status"] == "conflict"
            assert "revoked" in res["reason"].lower()
            assert store.skills.load("writer") == old
            # Candidate bytes mismatch rejected directly in _commit
            cand = store.apply(
                "writer", [{"op": "append", "content": "New."}],
                base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
            )
            tampered = type(cand)(**{**cand.__dict__, "raw": cand.raw + b"\nTAMPERED"})
            with pytest.raises(ValueError, match="digest"):
                store._commit(old, tampered, "ev-tamper", "reason", "unvalidated")
        finally:
            await rt.close()

    asyncio.run(run())


def test_concurrent_conflict_preserves_old_file_and_does_not_advance_best_score(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), {"cases": [_scoped_case("c1", "writer")]})

    async def fake_exec(snap, c, context=None):
        if snap != old:
            # Simulate concurrent external edit during validation -> OCC conflict at commit!
            old.path.write_text(old.raw.decode("utf-8") + "\nConcurrent edit.\n", encoding="utf-8")
        return {"passed": snap != old, "hard_checks": [], "hard_failures": 0, "final": "", "artifacts": {}, "attribution_valid": True}

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Candidate."}]}

    async def run():
        monkeypatch.setattr(gate, "_execute_case", fake_exec)
        try:
            res = await store.maintain({"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=gate)
            assert res["status"] == "conflict"
            assert "Concurrent edit." in old.path.read_text(encoding="utf-8")
            assert "Candidate." not in old.path.read_text(encoding="utf-8")
            # Crucial Section 12 check: approved evaluation that failed to publish must NOT advance _best_by_skill!
            assert gate._best_by_skill == {}
        finally:
            await rt.close()

    asyncio.run(run())


def test_cache_isolated_across_scoring_and_loading_modes(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    snap = SkillStore(tmp_path, skill_dirs=[]).load("writer")
    rt, _, _ = _offline_runtime()
    scoped_c = _scoped_case("c1", "writer")
    legacy_c = {k: v for k, v in scoped_c.items() if k not in {"skill_id", "role", "split"}}
    assert _cache_key(rt, snap, scoped_c) != _cache_key(rt, snap, legacy_c)
    asyncio.run(rt.close())


# ---------------------------------------------------------------------------
# Group 4: ReplayCapture, Redaction, Private Paths, Drafts, Seen-Task Leakage, Budget
# ---------------------------------------------------------------------------

def test_replay_capture_first_access_preimage_and_new_file_none(tmp_path):
    (tmp_path / "data.txt").write_text("count=10", encoding="utf-8")
    rt, _, _ = _offline_runtime([
        ModelResponse("", tool_calls=(ToolCall("r1", "read_file", {"path": "data.txt"}),), usage=Usage(10, 5)),
        ModelResponse("", tool_calls=(
            ToolCall("w1", "write_file", {"path": "data.txt", "content": "count=20"}),
            ToolCall("w2", "write_file", {"path": "new.txt", "content": "created"}),
        ), usage=Usage(10, 5)),
        ModelResponse("Updated data.txt and created new.txt.", usage=Usage(10, 5)),
    ])
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("c1", "writer")]}), encoding="utf-8")
    rt.skill_evolution = {"enabled": True, "validation_manifest": str(manifest)}
    agent = Agent(tmp_path, rt, permission_mode="bypassPermissions", enable_memory=False, enable_evolution=True)
    try:
        asyncio.run(agent.run_once("Update count"))
        snap = agent._pending_window["replay"]
        assert snap["complete"] is True
        # First-access preimage must preserve count=10 (NOT count=20)!
        assert snap["files"]["data.txt"] == "count=10"
        # Newly created file preimage must be None (NOT "")!
        assert "new.txt" in snap["files"] and snap["files"]["new.txt"] is None
        assert set(snap["written_paths"]) == {"data.txt", "new.txt"}
        persisted = agent.session.latest("pending_window")["replay"]
        assert "files" not in persisted
        assert persisted["complete"] is False
        pending_records = [
            row["data"] for row in map(json.loads, agent.session.export_jsonl().splitlines())
            if row["kind"] == "pending_window"
        ]
        assert "count=10" not in json.dumps(pending_records)
    finally:
        asyncio.run(agent.close())


def test_replay_capture_size_count_path_binary_and_secret_limits():
    # Single file > 64 KiB
    c_big = ReplayCapture("t1", [])
    c_big.file("big.txt", b"x" * (MAX_FILE_BYTES + 1))
    assert not c_big.snapshot()["complete"] and c_big.snapshot()["reason"] == "files_exceed_replay_limit"

    # More than 8 files
    c_many = ReplayCapture("t2", [])
    for i in range(MAX_FILES + 1):
        c_many.file(f"f{i}.txt", b"ok")
    assert not c_many.snapshot()["complete"] and c_many.snapshot()["reason"] == "files_exceed_replay_limit"

    # Path escape & .env
    c_esc = ReplayCapture("t3", [])
    c_esc.file("../secret.txt", b"x")
    assert c_esc.snapshot()["reason"] == "unsupported_input_path"

    c_env = ReplayCapture("t4", [])
    c_env.file(".env.local", b"FOO=bar")
    assert c_env.snapshot()["reason"] == "unsupported_input_path"

    # Binary file
    c_bin = ReplayCapture("t5", [])
    c_bin.file("img.bin", b"\x00\xff\xfe")
    assert c_bin.snapshot()["reason"] == "non_text_input"

    # Secret inside workspace file
    c_sec = ReplayCapture("t6", [])
    c_sec.file("config.txt", b"OPENAI_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz1234")
    assert c_sec.snapshot()["reason"] == "sensitive_input_detected"


def test_replay_capture_marks_unsupported_tools_non_replayable(tmp_path):
    rt, _, _ = _offline_runtime([
        ModelResponse("", tool_calls=(ToolCall("l1", "list_files", {"path": "."}),), usage=Usage(10, 5)),
        ModelResponse("Listed files.", usage=Usage(5, 2)),
    ])
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("c1", "writer")]}), encoding="utf-8")
    rt.skill_evolution = {"enabled": True, "validation_manifest": str(manifest)}
    agent = Agent(tmp_path, rt, permission_mode="bypassPermissions", enable_memory=False, enable_evolution=True)
    try:
        asyncio.run(agent.run_once("List workspace"))
        snap = agent._pending_window["replay"]
        assert snap["complete"] is False
        assert snap["reason"] == "unsupported_tool:list_files"
    finally:
        asyncio.run(agent.close())


@pytest.mark.parametrize("configured_gate", [True, False])
def test_redaction_and_private_replay_path_protection(tmp_path, configured_gate):
    raw = "Use token sk-ant-secretvalue1234567890 and Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"
    assert contains_secret(raw) is True
    clean, had = redact(raw)
    assert had is True
    assert "sk-ant-secretvalue" not in clean
    assert "eyJhbGciOiJIUzI1NiJ9" not in clean

    # Ordinary agent tools MUST be blocked from reading .weyra/skill-evolution/replay-drafts!
    rt, _, _ = _offline_runtime()
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("c1", "writer")]}), encoding="utf-8")
    gate = None
    if configured_gate:
        rt.skill_evolution = {"enabled": True, "validation_manifest": str(manifest)}
    else:
        gate = SkillValidationGate(rt, Budget(), manifest)
    agent = Agent(
        tmp_path, rt, permission_mode="bypassPermissions", enable_memory=False, enable_evolution=True,
        evolution_validation_gate=gate,
    )
    try:
        draft_file = tmp_path / ".weyra" / "skill-evolution" / "replay-drafts" / "d1.json"
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text('{"secret": true}', encoding="utf-8")
        with pytest.raises(PermissionError, match="Host validation data"):
            agent.tools.resolve_path(".weyra/skill-evolution/replay-drafts/d1.json")
        with pytest.raises(PermissionError, match="Host validation data"):
            agent.tools.resolve_path("cases.json")
        cache = ".weyra/internal/skill-validation-cache/cached.json"
        with pytest.raises(PermissionError, match="Host validation data"):
            agent.tools.resolve_path(cache)

        async def check_delegated_tool_access():
            child = await agent.spawn_child()
            try:
                with pytest.raises(PermissionError, match="Host validation data"):
                    child.tools.resolve_path("cases.json")
                with pytest.raises(PermissionError, match="Host validation data"):
                    child.tools.resolve_path(cache)
            finally:
                await child.close()

        asyncio.run(check_delegated_tool_access())
    finally:
        asyncio.run(agent.close())


@pytest.mark.parametrize("case_key", ["cases", "tasks", "validation"])
def test_replay_draft_review_approval_and_deduplication(tmp_path, case_key):
    _write_skill(tmp_path, "report-writing", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({case_key: [_scoped_case("v1", "report-writing")]}), encoding="utf-8")

    evidence = {
        "turn_id": "turn-42",
        "user": "Summarize data.txt",
        "feedback": "Please keep only ACTIVE rows (not sk-proj-1234567890abcdefghij).",
        "replay": {
            "turn_id": "turn-42",
            "complete": True,
            "reason": "",
            "files": {"data.txt": "ID-1 | ACTIVE\nID-2 | ARCHIVED\n", "summary.txt": None},
            "written_paths": ["summary.txt"],
            "context": [],
            "system_instructions": "",
        },
    }
    draft = build_replay_draft(tmp_path, evidence, skill_id="report-writing")
    assert draft["review"]["status"] == "pending"
    assert "sk-proj-" not in draft["feedback_summary"]
    assert draft["case"]["rubric"] == ""  # Raw feedback never auto-trusted as rubric!

    _, created1 = store.drafts.save(draft)
    _, created2 = store.drafts.save(draft)
    assert created1 is True and created2 is False

    # Cannot approve without explicit verified criteria
    with pytest.raises(ValueError, match="acceptance criteria"):
        store.drafts.approve(draft["id"], manifest)

    with pytest.raises(ValueError, match="development"):
        store.drafts.approve(
            draft["id"], manifest, split="validation", expected_artifacts={"summary.txt": "ID-1"},
        )
    with pytest.raises(ValueError, match="development"):
        _manifest_cases({"cases": [{**draft["case"], "split": "validation"}]}, require_scoped=True)

    # Approve with verified expected_artifacts -> registers once; second approval deduplicates!
    r1 = store.drafts.approve(
        draft["id"], manifest, split="development", expected_artifacts={"summary.txt": "ID-1"}
    )
    r2 = store.drafts.approve(
        draft["id"], manifest, split="development", expected_artifacts={"summary.txt": "ID-1"}
    )
    assert r1["status"] == "registered"
    assert r2["status"] == "duplicate"
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(saved) == {case_key}
    assert [case["id"] for case in saved[case_key]] == ["v1", draft["id"]]
    reviewed = store.drafts.get(draft["id"])
    with pytest.raises(ValueError, match="Registered replay case differs"):
        store.drafts.approve(draft["id"], manifest, expected_artifacts={"summary.txt": "different"})
    assert store.drafts.get(draft["id"]) == reviewed
    assert json.loads(manifest.read_text(encoding="utf-8")) == saved


def test_seen_turn_excluded_from_independent_validation_and_dev_replay_early_reject(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    rt, _, _ = _offline_runtime()

    # Case 1: Only validation case matches current turn_id -> excluded from independent validation -> deferred!
    gate_leak = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("leaked", "writer", split="validation", source_turn_id="turn-99"),
    ]})

    async def fail_propose(_):
        pytest.fail("Must defer when only validation case is the current seen turn")

    # Case 2: Reviewed development case fails on candidate -> rejects early without running validation cases!
    gate_dev = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("dev-1", "writer", split="development"),
        _scoped_case("val-1", "writer", split="validation"),
    ]})
    executed_ids: list[str] = []

    async def exec_dev_fail(snap, case, context=None):
        executed_ids.append(case["id"])
        return {"passed": False, "hard_checks": [], "hard_failures": 0, "final": "", "artifacts": {}, "attribution_valid": True}

    async def propose_ok(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Candidate."}]}

    async def run():
        try:
            r_leak = await store.maintain(
                {"skill_id": "writer", "turn_id": "turn-99", "user": "Prompt for leaked"},
                fail_propose,
                permission_mode="acceptEdits",
                validation_gate=gate_leak,
            )
            assert (r_leak["status"], r_leak["reason"]) == ("deferred", "no_matching_validation_cases")

            monkeypatch.setattr(gate_dev, "_execute_case", exec_dev_fail)
            r_dev = await store.maintain(
                {"skill_id": "writer"},
                propose_ok,
                permission_mode="acceptEdits",
                validation_gate=gate_dev,
            )
            assert r_dev["status"] == "rejected"
            assert r_dev["reason"] == "development_replay_failed"
            assert r_dev["validation_report"]["complete_validation"] is False
            # Validation case was NEVER run because development replay failed fast!
            assert set(executed_ids) == {"dev-1"}
            assert store.skills.load("writer") == old
        finally:
            await rt.close()

    asyncio.run(run())


def test_budget_exhausted_preserves_original_skill_and_defers(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    old = store.skills.load("writer")
    rt, _, _ = _offline_runtime([ModelResponse("x", usage=Usage(500, 500))])
    budget = Budget(token_limit=1)
    gate = SkillValidationGate(rt, budget, {"cases": [_scoped_case("c1", "writer")]})

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Cand."}]}

    async def run():
        try:
            res = await store.maintain(
                {"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=gate
            )
            assert res["status"] == "deferred"
            assert store.skills.load("writer") == old
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Group 5: Public Benchmark Adapters & Paired Evaluation Metrics (P2)
# ---------------------------------------------------------------------------

def test_public_benchmark_adapters_and_paired_experiment(tmp_path):
    # Native skill-up grading is opt-in and yields no verdict without its pinned checkout.
    smoke = run_skill_up_smoke()
    assert smoke["kind"] == "native_rule_grader_smoke"
    assert smoke["status"] == "unavailable"
    assert smoke["reason"] == "skill_up_repo_not_configured"

    # 2. SkillLearnBench pilot split integrity (2 dev, 2 protected, 2 validation affected, 5 test = 11)
    split_info = validate_pilot_split(SKILLLEARNBENCH_PILOT_SPLIT)
    assert split_info["total_instances"] == 11
    assert split_info["counts"] == {
        "development": 2,
        "validation_protected": 2,
        "validation_affected": 2,
        "test": 5,
    }
    # Leakage detection check
    leaked = {
        "family": [
            {"instance": "instance-1", "split": "development", "role": "affected"},
            {"instance": "instance-1", "split": "test", "role": "holdout"},
        ]
    }
    with pytest.raises(ValueError, match="Split leakage"):
        validate_pilot_split(leaked)

    # A missing upstream checkout produces a preflight failure, never a verifier verdict.
    adapter = SkillLearnBenchAdapter()
    wheel = tmp_path / "weyra-0.1.4-py3-none-any.whl"
    wheel.touch()
    result = adapter.run_pilot_trial(
        "offer-letter-generator", "instance-4", model="gpt-5-mini", wheel=wheel, trials_dir=tmp_path,
    )
    assert result["status"] == "unavailable"
    assert result.get("upstream_result") is None
    with pytest.raises(ValueError, match="Unknown SkillLearnBench pilot instance"):
        adapter.run_pilot_trial(
            "offer-letter-generator", "instance-999", model="gpt-5-mini", wheel=wheel, trials_dir=tmp_path,
        )

    # 4. Zero-denominator metrics report N/A (never fake 100%)
    zero_metrics = compute_paired_metrics([])
    assert zero_metrics["repair_rate"]["display"] == "N/A"
    assert zero_metrics["retention_rate"]["display"] == "N/A"
    assert zero_metrics["cost_per_promotion"] == "N/A"

    # 5. Experiment 1: Paired fixed-candidate gate comparison
    exp1 = asyncio.run(run_paired_gate_experiment_offline())
    assert exp1["public_holdout_executed"] is False
    for name in ("legacy_gate", "scoped_gate"):
        assert exp1[name]["metrics"]["holdout_success_rate"]["display"] == "N/A"
    assert exp1["legacy_gate"]["metrics"]["false_promotion"] > 0
    assert exp1["scoped_gate"]["metrics"]["false_promotion"] == 0
    assert exp1["scoped_gate"]["metrics"]["valid_promotion"] == 1
    assert exp1["scoped_gate"]["metrics"]["validation_relevance"]["value"] == 1.0
    assert exp1["scoped_gate"]["metrics"]["retention_rate"]["value"] == 1.0
    # Verify retained version is recorded for every scenario (old on reject/defer, candidate on update)
    by_name = {row["scenario"]: row for row in exp1["scoped_gate"]["scenarios"]}
    assert by_name["real_fix_no_regression"]["retained_version"] == "1.0.1"
    assert by_name["load_only_diff"]["retained_version"] == "1.0.0"
    assert by_name["fix_breaks_protected"]["retained_version"] == "1.0.0"
    assert by_name["no_matching_validation"]["proposal_calls"] == 0
    assert by_name["tampered_report"]["status"] == "conflict"
