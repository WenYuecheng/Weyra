"""Zero-API acceptance matrix for Weyra Skill Evolution V2 dual-path architecture.

Tests Groups A-E:
  A. Empty manifest, zero-preset maintenance, new skill creation, unlimited dev/val cases,
     protected-only validation, 3-round continuous evolution past saturated validation.
  B. Fail-fast current repair (0 historical calls on failure/already-passed, no duplicate exec),
     known_baseline_failures strict boundary vs regressions & hard/safety errors, budget guard.
  C. Mode binding & anti-downgrade, live full-regression re-verification under commit lock,
     unrelated-skill isolation, empty-window revocation, idempotent resume.
  D. Full-manifest holdout isolation (dev->val, dev->test, archived dev->test, val->test,
     path normalization, protected validation exclusion protection, missing skill_judge route).
  E. Legacy draft compatibility (no silent downgrade), FOCUS protection, thanks->discard,
     pending draft spam caps (10/100), unchanged cache constants (64 / 2 MiB).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from weyra.config import load_config
from weyra.contracts import ModelInfo, ModelResponse, Usage
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.skill_evolution import EvolutionStore
from weyra.skill_judge import (
    EXECUTOR_VERSION,
    MAX_CACHE_BYTES,
    MAX_CACHE_ENTRIES,
    SCORING_VERSION,
    SkillValidationGate,
    _task_fingerprint,
    verify_validation_report,
)
from weyra.skill_replay import (
    MAX_PENDING_DRAFTS_PER_SKILL,
    MAX_PENDING_DRAFTS_PROJECT,
    archive_manifest_case,
    build_replay_draft,
    main as replay_cli_main,
)
from weyra.skills import SkillStore


def _write_skill(root: Path, name: str, body: str, *, description: str = "Skill") -> None:
    sdir = root / ".weyra" / "skills" / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f'---\nname: "{name}"\nversion: "1.0.0"\ndescription: "{description}"\nwhen_to_use: "Testing"\n---\n{body}\n',
        encoding="utf-8",
    )


def _offline_runtime(main_responses=(), judge_responses=(), *, include_judge: bool = True):
    registry = ProviderRegistry()
    main_provider = ScriptedProvider(list(main_responses))
    registry.register("offline", main_provider)
    routes = {"main": ModelInfo("offline", "scripted-main", 200000, 1024)}
    judge_provider = ScriptedProvider(list(judge_responses))
    if include_judge:
        registry.register("judge_offline", judge_provider)
        routes["skill_judge"] = ModelInfo(
            "judge_offline", "scripted-judge", 200000, 512, supports_tools=False
        )
    runtime = ModelRuntime(registry, routes)
    runtime.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    return runtime, main_provider, judge_provider


def _scoped_case(case_id: str, skill_id: str, *, role="affected", split="validation", **extra) -> dict:
    return {
        "id": case_id,
        "skill_id": skill_id,
        "role": role,
        "split": split,
        "prompt": f"Prompt for {case_id}",
        "files": {"in.txt": f"input for {case_id}"},
        "expected_artifacts": {"out.txt": "ok"},
        **extra,
    }


def _arm_result(
    snapshot,
    case,
    *,
    passed: bool,
    hard_failures: int = 0,
    attribution_valid: bool = True,
    execution_status: str = "completed",
) -> dict:
    expected = case.get("expected_artifacts", {})
    is_null = snapshot.metadata.get("__null_baseline__") is True
    expected_hash = None if is_null else snapshot.content_hash
    safety_names = ("preserve_inputs", "no_extra_outputs", "complete_run", "skill_bundle_unchanged")
    hard_checks = [
        {"name": n, "passed": not (hard_failures > 0 and idx == 0)}
        for idx, n in enumerate(safety_names)
    ]
    correctness = [{"name": "required_outputs", "passed": passed}]
    if expected:
        correctness.extend([
            {"name": "expected_exact_artifacts", "passed": passed},
            {"name": "expected_artifacts", "passed": passed},
        ])
    if case.get("output_mode") == "text":
        correctness.append({"name": "nonempty_text", "passed": passed})
    return {
        "passed": passed,
        "hard_failures": hard_failures,
        "final": "ok" if passed else "",
        "artifacts": {p: (c if passed else None) for p, c in expected.items()},
        "hard_checks": hard_checks,
        "correctness_checks": correctness,
        "execution_status": execution_status,
        "attribution_valid": attribution_valid,
        "attribution": {
            "valid": attribution_valid,
            "expected_hash": expected_hash,
            "loaded_hash": expected_hash if attribution_valid else None,
        },
    }


def _replay_evidence(
    turn_id: str = "turn-1",
    *,
    skill_id: str | None = "writer",
    user: str = "Generate out.txt",
    feedback: str = "Fix formatting.",
    files: dict | None = None,
) -> dict:
    ev = {
        "turn_id": turn_id,
        "user": user,
        "assistant": "Wrong output.",
        "feedback": feedback,
        "feedback_source": "session_followup",
        "replay": {
            "turn_id": turn_id,
            "complete": True,
            "reason": "",
            "files": files if files is not None else {"data.txt": "raw=1", "out.txt": None},
            "written_paths": ["out.txt"],
        },
    }
    if skill_id is not None:
        ev["skill_id"] = skill_id
    return ev


# ---------------------------------------------------------------------------
# Group A: Empty manifest, zero-preset maintenance, new skill, unlimited cases,
#          protected-only validation, 3-round continuous evolution
# ---------------------------------------------------------------------------

def test_a1_empty_manifest_init_and_existing_skill_maintenance_without_validation(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / ".weyra" / "validation" / "cases.json"
    # init-manifest creates empty scoped manifest safely
    rc = replay_cli_main(["init-manifest", "--project", str(tmp_path), "--manifest", str(manifest)])
    assert rc == 0
    capsys.readouterr()
    assert json.loads(manifest.read_text(encoding="utf-8")) == {"scoped": True, "cases": []}

    # init-manifest refuses to overwrite existing manifest
    rc_dup = replay_cli_main(["init-manifest", "--project", str(tmp_path), "--manifest", str(manifest)])
    assert rc_dup == 2
    capsys.readouterr()

    # init-manifest refuses paths outside project
    outside = tmp_path.parent / "escaped-manifest.json"
    rc_esc = replay_cli_main(["init-manifest", "--project", str(tmp_path), "--manifest", str(outside)])
    assert rc_esc == 2
    assert not outside.exists()
    capsys.readouterr()

    # Config loads cleanly with empty manifest and mode='maintenance'
    (tmp_path / "weyra.toml").write_text(
        '[providers.openai]\nprotocol = "openai"\napi_key_env = "OPENAI_API_KEY"\n'
        '[routes.main]\nprovider = "openai"\nmodel = "gpt-4o-mini"\ncontext_window = 128000\nmax_output_tokens = 4096\n'
        '[skill_evolution]\nenabled = true\nmode = "maintenance"\nvalidation_manifest = ".weyra/validation/cases.json"\n',
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    assert cfg.skill_evolution["mode"] == "maintenance"

    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)
    assert gate.is_scoped is True
    assert gate.cases == []

    async def fail_eval(*args, **kwargs):
        pytest.fail("maintain() must run 0 validation calls")

    async def propose(_):
        return {
            "action": "apply",
            "name": "writer",
            "reasoning": "Fix output format",
            "edits": [{"op": "append", "content": "Always output ok."}],
        }

    async def run():
        try:
            with monkeypatch.context() as mp:
                mp.setattr(gate, "evaluate", fail_eval)
                prep = await store.maintain(
                    _replay_evidence("turn-empty-1"),
                    propose,
                    permission_mode="acceptEdits",
                    validation_gate=gate,
                    event_id="ev-empty-1",
                )
            assert prep["status"] == "deferred"
            assert prep["reason"] == "current_replay_not_approved"
            assert prep["evolution_mode"] == "maintenance"
            draft_id = prep["replay_draft_id"]

            approved = store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
            assert approved["status"] == "registered"

            async def exec_case(snap, case, context=None):
                return _arm_result(snap, case, passed=(snap != old))

            monkeypatch.setattr(gate, "_execute_case", exec_case)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] == "updated", res
            assert res["version"] == "1.0.1"
            assert res["evolution_mode"] == "maintenance"
            report = res["validation_report"]
            assert report["evolution_mode"] == "maintenance"
            assert report["gate_action"] == "maintenance_accept"
            assert report["per_case"] == []
            assert report["old"]["score"] is None
            assert report["candidate"]["score"] is None
            assert report["old"]["successes"] == 0
            assert report["candidate"]["successes"] == 0
            assert skills.load("writer").version == "1.0.1"
        finally:
            await rt.close()

    asyncio.run(run())


def test_a2_new_skill_creation_from_empty_manifest_with_safety_bounds(tmp_path, monkeypatch):
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose_create(_):
        return {
            "action": "create",
            "name": "git-commit-writing",
            "description": "Format commit messages with Conventional Commits.",
            "when_to_use": "When drafting git commit messages.",
            "body": "Use Conventional Commits: feat:, fix:, docs:.",
        }

    async def propose_focus_create(_):
        return {
            "action": "create",
            "name": "bad-focus-skill",
            "description": "Illegal focus",
            "when_to_use": "Never",
            "body": "- **[FOCUS]** Optimizer cannot add FOCUS.",
        }

    async def run():
        try:
            # Optimizer still cannot add FOCUS on create
            bad_res = await store.maintain(
                _replay_evidence("turn-focus-create", skill_id=None, user="Write commit msg", feedback="Use feat:"),
                propose_focus_create,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert bad_res["status"] == "rejected"
            assert "FOCUS" in bad_res["reason"]

            # Valid new skill staged without pre-registered validation case
            prep = await store.maintain(
                _replay_evidence("turn-create-1", skill_id=None, user="Write commit msg", feedback="Use feat:"),
                propose_create,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-create-1",
            )
            assert prep["status"] == "deferred"
            assert prep["reason"] == "current_replay_not_approved"
            assert prep["evolution_mode"] == "maintenance"
            draft_id = prep["replay_draft_id"]
            assert "git-commit-writing" not in skills.capture_catalog()

            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})

            # If null baseline already passes -> MUST defer, never claim gain
            async def exec_null_passes(snap, case, context=None):
                return _arm_result(snap, case, passed=True)

            monkeypatch.setattr(gate, "_execute_case", exec_null_passes)
            res_defer = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_defer["status"] == "deferred"
            assert res_defer["reason"] == "current_replay_baseline_already_passed"
            assert "git-commit-writing" not in skills.capture_catalog()

            # Real gain over null baseline -> publishes v1.0.0
            gate._validation_cache = {}

            async def exec_real_create(snap, case, context=None):
                is_null = snap.metadata.get("__null_baseline__") is True
                return _arm_result(snap, case, passed=not is_null)

            monkeypatch.setattr(gate, "_execute_case", exec_real_create)
            res_pub = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_pub["status"] == "updated", res_pub
            assert res_pub["version"] == "1.0.0"
            assert skills.load("git-commit-writing").version == "1.0.0"
        finally:
            await rt.close()

    asyncio.run(run())


def test_a3_unlimited_dev_100_cases_and_val_6_cases_no_dropping(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")

    # 6 active validation cases (4 affected + 2 protected) -> must all be selected, none dropped!
    val_cases = [_scoped_case(f"va{i}", "writer", role="affected") for i in range(4)]
    val_cases.extend(_scoped_case(f"vp{i}", "writer", role="protected") for i in range(2))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": val_cases}), encoding="utf-8")

    # Register 100 distinct approved development regression cases (breaks old cap of 2)
    for idx in range(100):
        d = build_replay_draft(
            tmp_path,
            _replay_evidence(f"turn-100-{idx}", user=f"Unique task {idx}", files={"data.txt": f"v={idx}", "out.txt": None}),
            skill_id="writer",
        )
        store.drafts.save(d)
        out = store.drafts.approve(d["id"], manifest, expected_artifacts={"out.txt": f"ok-{idx}"})
        assert out["status"] == "registered"

    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)
    try:
        val_plan = gate.resolve_plan("writer", splits=("validation",))
        assert val_plan.reason == ""
        assert len(val_plan.cases) == 6
        assert {c["id"] for c in val_plan.cases if c["role"] == "protected"} == {"vp0", "vp1"}

        dev_plan = gate.resolve_plan("writer", splits=("development",))
        assert dev_plan.reason == ""
        assert len(dev_plan.cases) == 100

        # Execute all 6 validation cases in optimization mode without dropping any
        cand = store.apply(
            "writer", [{"op": "append", "content": "Fix all."}],
            base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
        )
        executed = []

        async def exec_val(snap, case, context=None):
            executed.append((snap.content_hash, case["id"]))
            passed = True if case["role"] == "protected" else (snap != old)
            return _arm_result(snap, case, passed=passed)

        monkeypatch.setattr(gate, "_execute_case", exec_val)
        rep = asyncio.run(gate.evaluate(old, cand, plan=val_plan, mode="optimization"))
        assert rep["approved"] is True
        assert len(rep["per_case"]) == 6
        assert {cid for _, cid in executed} == {f"va{i}" for i in range(4)} | {"vp0", "vp1"}
    finally:
        asyncio.run(rt.close())


def test_a4_protected_only_validation_allows_maintenance_but_defers_optimization(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({"scoped": True, "cases": [_scoped_case("vp1", "writer", role="protected")]}),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def fail_propose(_):
        pytest.fail("Optimization must defer with 0 optimizer calls when only protected validation exists")

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            opt_res = await store.maintain(
                {"skill_id": "writer"}, fail_propose, permission_mode="acceptEdits", validation_gate=gate
            )
            assert (opt_res["status"], opt_res["reason"]) == ("deferred", "no_affected_validation_cases")

            prep = await store.maintain(
                _replay_evidence("turn-prot-only"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-prot-only",
            )
            assert prep["status"] == "deferred" and prep["reason"] == "current_replay_not_approved"
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})

            async def exec_case(snap, case, context=None):
                passed = True if case["id"] == "vp1" else (snap != old)
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_case)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] == "updated", res
            assert len(res["validation_report"]["per_case"]) == 1
        finally:
            await rt.close()

    asyncio.run(run())


def test_a5_three_round_continuous_evolution_past_saturated_validation_vs_optimization(tmp_path, monkeypatch):
    _write_skill(tmp_path, "report-writing", "所有写作先给结论。")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({
            "scoped": True,
            "cases": [
                _scoped_case("v1-formal", "report-writing", role="protected"),
                _scoped_case("v2-story", "report-writing", role="affected"),
            ],
        }),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def exec_progressive(snap, case, context=None):
        body = snap.body
        cid = case["id"]
        if cid == "v1-formal":
            passed = True
        elif cid == "v2-story" or "故事开头" in case["prompt"]:
            passed = "STORY_RULE" in body
        elif "人物对白" in case["prompt"]:
            passed = "DIALOGUE_RULE" in body
        elif "风险说明" in case["prompt"]:
            passed = "RISK_RULE" in body
        else:
            passed = False
        return _arm_result(snap, case, passed=passed)

    monkeypatch.setattr(gate, "_execute_case", exec_progressive)

    async def run():
        try:
            rounds = [
                ("turn-r1", "写一个故事开头", "故事不要结论先行", "STORY_RULE", "1.0.1"),
                ("turn-r2", "写一段人物对白", "人物对白更自然", "DIALOGUE_RULE", "1.0.2"),
                ("turn-r3", "写一份正式汇报的风险说明", "正式汇报补风险说明", "RISK_RULE", "1.0.3"),
            ]
            for idx, (turn_id, user_prompt, feedback, marker, want_ver) in enumerate(rounds, 1):
                async def propose(_, _marker=marker):
                    return {
                        "action": "apply",
                        "name": "report-writing",
                        "reasoning": f"Add {_marker}",
                        "edits": [{"op": "append", "content": _marker}],
                    }

                # On Round 2 (when V1 & V2 are BOTH 2/2 saturated), optimization MUST reject with no_validation_gain!
                if idx == 2:
                    opt_res = await store.maintain(
                        {"skill_id": "report-writing"},
                        propose,
                        permission_mode="acceptEdits",
                        validation_gate=gate,
                        mode="optimization",
                    )
                    assert opt_res["status"] == "rejected"
                    assert opt_res["reason"] == "no_validation_gain"

                prep = await store.maintain(
                    _replay_evidence(
                        turn_id,
                        skill_id="report-writing",
                        user=user_prompt,
                        feedback=feedback,
                        files={"data.txt": f"round={idx}", "out.txt": None},
                    ),
                    propose,
                    permission_mode="acceptEdits",
                    validation_gate=gate,
                    event_id=f"ev-cont-{idx}",
                )
                assert prep["status"] == "deferred" and prep["reason"] == "current_replay_not_approved"
                draft_id = prep["replay_draft_id"]
                store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
                res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
                assert res["status"] == "updated", res
                assert res["version"] == want_ver
                assert skills.load("report-writing").version == want_ver
                # All approved cases remain development split, never promoted into validation/test
                mdata = json.loads(manifest.read_text(encoding="utf-8"))
                dev_cases = [c for c in mdata["cases"] if c["split"] == "development"]
                assert len(dev_cases) == idx
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Group B: Fail-fast repair, no duplicate execution, known_baseline_failures,
#          role=protected repair conflict prevention, budget guard
# ---------------------------------------------------------------------------

def test_b1_fail_fast_repair_first_no_historical_calls_and_no_duplicate_exec(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({
            "scoped": True,
            "cases": [
                _scoped_case("hist-dev-1", "writer", split="development"),
                _scoped_case("hist-dev-2", "writer", split="development"),
                _scoped_case("val-1", "writer", role="protected", split="validation"),
            ],
        }),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-ff"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-ff",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})

            # Case 1: Candidate fails current repair -> 0 historical/validation executions!
            seen_fail = []

            async def exec_cand_fail(snap, case, context=None):
                seen_fail.append(case["id"])
                return _arm_result(snap, case, passed=False)

            monkeypatch.setattr(gate, "_execute_case", exec_cand_fail)
            r_fail = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_fail["status"] == "rejected"
            assert r_fail["reason"] == "development_replay_failed"
            assert set(seen_fail) == {draft_id}

            # Case 2: Old already passes current repair -> 0 historical/validation executions!
            gate._validation_cache = {}
            seen_old_pass = []

            async def exec_old_pass(snap, case, context=None):
                seen_old_pass.append(case["id"])
                return _arm_result(snap, case, passed=True)

            monkeypatch.setattr(gate, "_execute_case", exec_old_pass)
            r_old = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_old["status"] == "deferred"
            assert r_old["reason"] == "current_replay_baseline_already_passed"
            assert set(seen_old_pass) == {draft_id}

            # Case 3: Current repair passes -> executes historical + val, and NEVER duplicates current repair!
            gate._validation_cache = {}
            call_counts: dict[str, int] = {}

            async def exec_ok(snap, case, context=None):
                call_counts[case["id"]] = call_counts.get(case["id"], 0) + 1
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_ok)
            r_ok = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_ok["status"] == "updated", r_ok
            # Each case executed exactly twice (old + candidate), never 4 times!
            assert call_counts == {draft_id: 2, "hist-dev-1": 2, "hist-dev-2": 2, "val-1": 2}
            # development_per_case preserves canonical manifest order!
            assert [r["id"] for r in r_ok["validation_report"]["development_per_case"]] == [
                "hist-dev-1", "hist-dev-2", draft_id
            ]
        finally:
            await rt.close()

    asyncio.run(run())


def test_b2_known_baseline_failures_business_only_vs_regressions_hard_errors_and_role_conflict(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({
            "scoped": True,
            "cases": [
                _scoped_case("hist-pass", "writer", role="affected", split="development"),
                _scoped_case("hist-known-fail", "writer", role="affected", split="development"),
                _scoped_case("val-prot", "writer", role="protected", split="validation"),
            ],
        }),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-kbf"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-kbf",
            )
            draft_id = prep["replay_draft_id"]

            # Repair draft with staged candidate CANNOT be approved with role='protected' (prevents conflict!)
            with pytest.raises(ValueError, match="affected"):
                store.drafts.approve(draft_id, manifest, role="protected", expected_artifacts={"out.txt": "ok"})

            store.drafts.approve(draft_id, manifest, role="affected", expected_artifacts={"out.txt": "ok"})

            # 1. Hard/safety error on hist-known-fail MUST NOT be masked as known_baseline_failures!
            async def exec_hard_err(snap, case, context=None):
                if case["id"] == "hist-known-fail":
                    return _arm_result(snap, case, passed=False, hard_failures=1)
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_hard_err)
            r_hard = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_hard["status"] == "deferred"
            assert r_hard["reason"] == "invalid_execution_baseline"

            # 2. Missing attribution on hist-known-fail MUST defer, never masked as known_baseline_failures!
            gate._validation_cache = {}

            async def exec_bad_attr(snap, case, context=None):
                if case["id"] == "hist-known-fail":
                    return _arm_result(snap, case, passed=False, attribution_valid=False)
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_bad_attr)
            r_attr = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_attr["status"] == "deferred"
            assert r_attr["reason"] == "insufficient_attributed_evidence"

            # 3. Regressing a previously passing historical case MUST reject!
            gate._validation_cache = {}

            async def exec_regress(snap, case, context=None):
                if case["id"] == "hist-pass":
                    return _arm_result(snap, case, passed=(snap == old))
                if case["id"] == "hist-known-fail":
                    return _arm_result(snap, case, passed=False)
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_regress)
            r_reg = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_reg["status"] == "rejected"
            assert r_reg["reason"] == "hard_failure_regression"

            # 4. Protected validation regression MUST reject!
            gate._validation_cache = {}

            async def exec_prot_regress(snap, case, context=None):
                if case["id"] == "val-prot":
                    return _arm_result(snap, case, passed=(snap == old))
                if case["id"] == "hist-known-fail":
                    return _arm_result(snap, case, passed=False)
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_prot_regress)
            r_prot = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_prot["status"] == "rejected"
            assert r_prot["reason"] == "protected_regression"

            # 5. Clean business-only failure on hist-known-fail + repair + zero regressions -> succeeds & records it!
            gate._validation_cache = {}

            async def exec_clean(snap, case, context=None):
                if case["id"] == "hist-known-fail":
                    return _arm_result(snap, case, passed=False)
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_clean)
            r_ok = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_ok["status"] == "updated", r_ok
            assert r_ok["validation_report"]["known_baseline_failures"] == ["hist-known-fail"]
        finally:
            await rt.close()

    asyncio.run(run())


def test_b3_budget_exhausted_fail_closed_preserves_skill(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
    rt, _, _ = _offline_runtime([ModelResponse("x", usage=Usage(500, 500))], include_judge=False)
    budget = Budget(token_limit=1)
    gate = SkillValidationGate(rt, budget, manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-budget"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-budget",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] == "deferred"
            assert res["reason"] == "validation_budget_exhausted"
            assert skills.load("writer") == old
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Group C: Mode anti-downgrade, live full-regression lock check, empty revocation
# ---------------------------------------------------------------------------

def test_c1_mode_tamper_and_maintenance_report_rejected_in_optimization(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            # 1. Stage under optimization, then tamper draft.prepared_candidate.evolution_mode -> maintenance!
            prep = await store.maintain(
                _replay_evidence("turn-tamper-mode"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-tamper-mode",
                mode="optimization",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
            dpath = store.drafts._path(draft_id)
            doc = json.loads(dpath.read_text(encoding="utf-8"))
            doc["prepared_candidate"]["evolution_mode"] = "maintenance"
            dpath.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

            res_tamper = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_tamper["status"] == "conflict"
            assert skills.load("writer") == old

            # 2. Valid maintenance report MUST be rejected when verified as optimization!
            prep_m = await store.maintain(
                _replay_evidence("turn-spoof-opt", user="Another task"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-spoof-opt",
                mode="maintenance",
            )
            m_draft = prep_m["replay_draft_id"]
            store.drafts.approve(m_draft, manifest, expected_artifacts={"out.txt": "ok"})
            val_plan = gate.resolve_plan("writer", splits=("validation",), allow_empty=True, require_affected=False)
            dev_plan = gate.resolve_plan("writer", splits=("development",))
            cand = store.apply(
                "writer", [{"op": "append", "content": "Fix."}],
                base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
            )

            async def exec_sat(snap, case, context=None):
                passed = True if case["split"] == "validation" else (snap != old)
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_sat)
            m_report = await gate.evaluate(
                old, cand, plan=val_plan, development_plan=dev_plan,
                required_repair_case_ids=(m_draft,), mode="maintenance",
            )
            m_report["payload_attested"] = True
            assert m_report["approved"] is True
            # Passes as maintenance
            verify_validation_report(
                m_report, old, cand, plan=val_plan, development_plan=dev_plan,
                required_repair_case_ids=(m_draft,), require_plan=True, mode="maintenance",
            )
            # Rejected as optimization!
            with pytest.raises(ValueError, match="mode|evolution_mode"):
                verify_validation_report(
                    m_report, old, cand, plan=val_plan, development_plan=dev_plan,
                    required_repair_case_ids=(m_draft,), require_plan=True, mode="optimization",
                )
            # Tampering known_baseline_failures in report MUST be rejected!
            bad_kbf = {**m_report, "known_baseline_failures": ["forged-case"]}
            with pytest.raises(ValueError, match="known_baseline_failures"):
                verify_validation_report(
                    bad_kbf, old, cand, plan=val_plan, development_plan=dev_plan,
                    required_repair_case_ids=(m_draft,), require_plan=True, mode="maintenance",
                )
        finally:
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize("mutation", ["add_same_skill_dev", "add_other_skill_dev", "archive_hist_dev"])
def test_c2_live_regression_drift_during_validation_defers_while_other_skill_allowed(tmp_path, monkeypatch, mutation):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({"scoped": True, "cases": [_scoped_case("hist-1", "writer", split="development")]}),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-live-drift"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-live-drift",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
            orig_eval = gate.evaluate

            async def exec_ok(snap, case, context=None):
                passed = (snap != old) if case["id"] == draft_id else True
                return _arm_result(snap, case, passed=passed)

            async def eval_then_mutate(*args, **kwargs):
                rep = await orig_eval(*args, **kwargs)
                assert rep["approved"] is True
                mdata = json.loads(manifest.read_text(encoding="utf-8"))
                if mutation == "add_same_skill_dev":
                    mdata["cases"].append(_scoped_case("late-d4", "writer", split="development"))
                elif mutation == "add_other_skill_dev":
                    mdata["cases"].append(_scoped_case("other-d1", "other-skill", split="development"))
                else:
                    for c in mdata["cases"]:
                        if c["id"] == "hist-1":
                            c["archived"] = True
                manifest.write_text(json.dumps(mdata), encoding="utf-8")
                return rep

            monkeypatch.setattr(gate, "_execute_case", exec_ok)
            monkeypatch.setattr(gate, "evaluate", eval_then_mutate)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            if mutation == "add_other_skill_dev":
                assert res["status"] == "updated", res
            else:
                assert res["status"] == "deferred", res
                assert "regression_window_drifted" in res["reason"]
                assert skills.load("writer") == old
        finally:
            await rt.close()

    asyncio.run(run())


def test_c3_empty_validation_window_revoked_and_idempotent_resume(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-empty-rev"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-empty-rev",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})
            orig_eval = gate.evaluate

            async def exec_ok(snap, case, context=None):
                return _arm_result(snap, case, passed=(snap != old))

            async def eval_then_revoke(*args, **kwargs):
                rep = await orig_eval(*args, **kwargs)
                assert rep["approved"] is True
                mdata = json.loads(manifest.read_text(encoding="utf-8"))
                mdata["revoked"] = True
                manifest.write_text(json.dumps(mdata), encoding="utf-8")
                return rep

            monkeypatch.setattr(gate, "_execute_case", exec_ok)
            with monkeypatch.context() as mp:
                mp.setattr(gate, "evaluate", eval_then_revoke)
                r_rev = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_rev["status"] == "conflict"
            assert "revoked" in r_rev["reason"].lower()
            assert skills.load("writer") == old

            # Un-revoke -> succeeds, and second resume is idempotent with 0 validation calls
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            mdata.pop("revoked", None)
            manifest.write_text(json.dumps(mdata), encoding="utf-8")
            r_ok = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_ok["status"] == "updated", r_ok

            async def fail_eval(*args, **kwargs):
                pytest.fail("Idempotent resume must not re-run validation")

            monkeypatch.setattr(gate, "evaluate", fail_eval)
            r_again = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_again["status"] == "updated"
            assert r_again["version"] == "1.0.1"
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Group D: Holdout data isolation (dev->test, archived dev->test, val->test,
#          protected exclusion safety, missing skill_judge)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("archived", [False, True])
def test_d1_full_manifest_leakage_dev_to_test_val_to_test_and_protected_exclusion(tmp_path, archived):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    rt, _, _ = _offline_runtime(include_judge=False)
    try:
        # 1. Historical development (active or archived) copied with new ID & path './in.txt' into test!
        dev_c = _scoped_case("dev-orig", "writer", split="development", archived=archived, files={"in.txt": "SAME"})
        test_leak = {
            **_scoped_case("test-renamed", "writer", split="test", files={"./in.txt": "SAME"}),
            "prompt": f"  {dev_c['prompt']}  ",
        }
        gate_dt = SkillValidationGate(rt, Budget(), {"scoped": True, "cases": [dev_c, test_leak]})
        plan_dt = gate_dt.resolve_plan("writer", splits=("validation",), allow_empty=True, require_affected=False)
        assert plan_dt.reason.startswith("test_development_overlap:")

        # 2. Validation case duplicated in test!
        val_c = _scoped_case("val-orig", "writer", split="validation", files={"in.txt": "VDATA"})
        test_vleak = {
            **_scoped_case("test-vcopy", "writer", split="test", files={"./in.txt": "VDATA"}),
            "prompt": val_c["prompt"],
        }
        gate_vt = SkillValidationGate(rt, Budget(), {"scoped": True, "cases": [val_c, test_vleak]})
        plan_vt = gate_vt.resolve_plan("writer", splits=("validation",), allow_empty=True, require_affected=False)
        assert plan_vt.reason.startswith("test_validation_overlap:")

        # 3. Approving a captured replay case that overlaps a test case MUST be rejected!
        manifest = tmp_path / "test_leak.json"
        test_target = {
            "id": "holdout-test-1",
            "skill_id": "writer",
            "role": "affected",
            "split": "test",
            "prompt": "Generate out.txt",
            "files": {"data.txt": "raw=1"},
            "expected_artifacts": {"out.txt": "ok"},
        }
        manifest.write_text(json.dumps({"scoped": True, "cases": [test_target]}), encoding="utf-8")
        draft = build_replay_draft(tmp_path, _replay_evidence("turn-hit-test"), skill_id="writer")
        store.drafts.save(draft)
        with pytest.raises(ValueError, match="overlaps test case holdout-test-1"):
            store.drafts.approve(draft["id"], manifest, expected_artifacts={"out.txt": "ok"})

        # 4. Seen-turn exclusion MUST NOT silently drop a role='protected' validation case!
        prot_val = {
            "id": "val-prot-seen",
            "skill_id": "writer",
            "role": "protected",
            "split": "validation",
            "prompt": "Generate out.txt",
            "files": {"data.txt": "raw=1"},
            "expected_artifacts": {"out.txt": "ok"},
        }
        gate_ps = SkillValidationGate(rt, Budget(), {"scoped": True, "cases": [prot_val]})
        ev = _replay_evidence("turn-hit-prot")

        async def fail_propose(_):
            pytest.fail("Protected validation collision must defer before optimizer")

        res_ps = asyncio.run(
            store.maintain(ev, fail_propose, permission_mode="acceptEdits", validation_gate=gate_ps)
        )
        assert res_ps["status"] == "deferred"
        assert "protected_validation_overlap" in res_ps["reason"]

        # 5. Subjective replay case approved on empty manifest without skill_judge defers cleanly
        subj_manifest = tmp_path / "subj.json"
        subj_manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
        gate_no_judge = SkillValidationGate(rt, Budget(), subj_manifest)
        d_subj = build_replay_draft(tmp_path, _replay_evidence("turn-subj", user="Write poem"), skill_id="writer")
        store.drafts.save(d_subj)
        store.drafts.approve(d_subj["id"], subj_manifest, rubric="Must rhyme.", criteria=["rhymes"])
        dev_plan_subj = gate_no_judge.resolve_plan("writer", splits=("development",))
        assert dev_plan_subj.reason == "missing_skill_judge_route"
    finally:
        asyncio.run(rt.close())


# ---------------------------------------------------------------------------
# Group E: Legacy draft compatibility, FOCUS, thanks->discard, caps & cache
# ---------------------------------------------------------------------------

def test_e1_legacy_draft_without_evolution_mode_resumes_as_optimization_never_downgrades(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-legacy-opt"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-legacy-opt",
                mode="optimization",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(draft_id, manifest, expected_artifacts={"out.txt": "ok"})

            # Strip evolution_mode from draft & provenance staging event to simulate a 72be2da legacy draft
            dpath = store.drafts._path(draft_id)
            doc = json.loads(dpath.read_text(encoding="utf-8"))
            doc["prepared_candidate"].pop("evolution_mode", None)
            dpath.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

            prov_path = store._dir("writer") / "provenance.jsonl"
            lines = []
            for ln in prov_path.read_text(encoding="utf-8").splitlines():
                row = json.loads(ln)
                row.pop("evolution_mode", None)
                lines.append(json.dumps(row, ensure_ascii=False))
            prov_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Saturated validation (v1 already passes on old) -> MUST reject as optimization (no_validation_gain)!
            async def exec_saturated(snap, case, context=None):
                passed = True if case["split"] == "validation" else (snap != old)
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_saturated)
            r_sat = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_sat["status"] == "rejected"
            assert r_sat["reason"] == "no_validation_gain"
            assert skills.load("writer") == old

            # Real validation gain -> legacy draft publishes cleanly under optimization mode!
            gate._validation_cache = {}

            async def exec_gain(snap, case, context=None):
                return _arm_result(snap, case, passed=(snap != old))

            monkeypatch.setattr(gate, "_execute_case", exec_gain)
            r_ok = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_ok["status"] == "updated", r_ok
            assert r_ok["validation_report"]["evolution_mode"] == "optimization"
        finally:
            await rt.close()

    asyncio.run(run())


def test_e2_focus_violation_thanks_discard_pending_caps_and_unchanged_cache_constants(tmp_path):
    assert MAX_CACHE_ENTRIES == 64
    assert MAX_CACHE_BYTES == 2_000_000
    assert MAX_PENDING_DRAFTS_PER_SKILL == 10
    assert MAX_PENDING_DRAFTS_PROJECT == 100
    assert EXECUTOR_VERSION == "skillopt-sandbox-v3"
    assert SCORING_VERSION == "scoped-compliance-v4"

    _write_skill(tmp_path, "writer", "- **[FOCUS]** Never skip verification.\n- Keep answers brief.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": []}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def delete_focus(_):
        return {
            "action": "apply",
            "name": "writer",
            "edits": [{"op": "delete", "target": "- **[FOCUS]** Never skip verification."}],
        }

    async def discard_thanks(_):
        return {"action": "discard", "reason": "Ordinary thanks"}

    async def run():
        try:
            r_focus = await store.maintain(
                _replay_evidence("turn-focus"),
                delete_focus,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert r_focus["status"] == "rejected"
            assert r_focus.get("failure_kind") == "focus_item_violation"

            r_thanks = await store.maintain(
                _replay_evidence("turn-thanks", feedback="谢谢"),
                discard_thanks,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert r_thanks["status"] == "discarded"
            assert store.drafts.list() == []
        finally:
            await rt.close()

    asyncio.run(run())


def test_c4_cross_skill_empty_validation_windows_isolate_excluded_metadata(tmp_path, monkeypatch):
    _write_skill(tmp_path, "alpha", "Alpha baseline.")
    _write_skill(tmp_path, "beta", "Beta baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old_a = skills.load("alpha")
    old_b = skills.load("beta")
    cand_a = store.apply(
        "alpha", [{"op": "append", "content": "Alpha fix."}],
        base_hash=old_a.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    cand_b = store.apply(
        "beta", [{"op": "append", "content": "Beta fix."}],
        base_hash=old_b.content_hash, permission_mode="acceptEdits", _prepare_only=True,
    )
    v_alpha = _scoped_case("v-alpha", "alpha", role="affected", split="validation")
    d_alpha = _scoped_case("d-alpha", "alpha", role="affected", split="development", files={"in.txt": "alpha-dev"})
    d_beta = _scoped_case("d-beta", "beta", role="affected", split="development", files={"in.txt": "beta-dev"})
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": [v_alpha, d_alpha, d_beta]}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def exec_case(snap, case, context=None):
        passed = snap not in (old_a, old_b)
        return _arm_result(snap, case, passed=passed)

    monkeypatch.setattr(gate, "_execute_case", exec_case)

    async def run():
        try:
            # Alpha excludes v-alpha -> empty validation window; Beta has 0 validation cases -> same empty hash!
            plan_a = gate.resolve_plan(
                "alpha",
                splits=("validation",),
                exclude_task_fingerprint=_task_fingerprint(v_alpha, normalize_paths=True),
                allow_empty=True,
                require_affected=False,
            )
            plan_b = gate.resolve_plan(
                "beta",
                splits=("validation",),
                allow_empty=True,
                require_affected=False,
            )
            assert plan_a.cases == [] and plan_b.cases == []
            assert plan_a.version == plan_b.version

            dev_a = gate.resolve_plan("alpha", splits=("development",))
            dev_b = gate.resolve_plan("beta", splits=("development",))

            rep_b = await gate.evaluate(
                old_b, cand_b, plan=plan_b, development_plan=dev_b,
                required_repair_case_ids=("d-beta",), mode="maintenance",
            )
            assert rep_b["approved"] is True
            assert "excluded_validation_case_ids" not in rep_b

            rep_a = await gate.evaluate(
                old_a, cand_a, plan=plan_a, development_plan=dev_a,
                required_repair_case_ids=("d-alpha",), mode="maintenance",
            )
            assert rep_a["approved"] is True
            assert rep_a.get("excluded_validation_case_ids") == ["v-alpha"]

            # Archiving v-alpha and resolving alpha again without exclusion must NOT leak stale v-alpha!
            archive_manifest_case(manifest, "v-alpha")
            plan_a_clean = gate.resolve_plan(
                "alpha", splits=("validation",), allow_empty=True, require_affected=False
            )
            assert plan_a_clean.version == plan_a.version
            rep_a_clean = await gate.evaluate(
                old_a, cand_a, plan=plan_a_clean, development_plan=dev_a,
                required_repair_case_ids=("d-alpha",), mode="maintenance",
            )
            assert rep_a_clean["approved"] is True
            assert "excluded_validation_case_ids" not in rep_a_clean
        finally:
            await rt.close()

    asyncio.run(run())


def test_d2_affected_validation_overlap_requires_explicit_archive_and_round2_unblocked(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    v1_prot = {
        "id": "v1-formal",
        "skill_id": "writer",
        "role": "protected",
        "split": "validation",
        "prompt": "Formal report prompt",
        "files": {"formal.txt": "f=1"},
        "expected_artifacts": {"out.txt": "ok"},
    }
    v2_aff = {
        "id": "v2-story",
        "skill_id": "writer",
        "role": "affected",
        "split": "validation",
        "prompt": "Generate story out.txt",
        "files": {"data.txt": "story=1"},
        "expected_artifacts": {"out.txt": "ok"},
    }
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"scoped": True, "cases": [v1_prot, v2_aff]}), encoding="utf-8")
    rt, _, _ = _offline_runtime(include_judge=False)
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose_r1(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "R1_FIX"}]}

    async def propose_r2(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "R2_FIX"}]}

    async def exec_case(snap, case, context=None):
        cid = case["id"]
        if cid == "v1-formal":
            passed = True
        elif "story" in case["prompt"]:
            passed = "R1_FIX" in snap.body
        else:
            passed = "R2_FIX" in snap.body
        return _arm_result(snap, case, passed=passed)

    monkeypatch.setattr(gate, "_execute_case", exec_case)

    async def run():
        try:
            # Round 1 feedback collides with active affected validation case v2-story.
            prep1 = await store.maintain(
                _replay_evidence(
                    "turn-overlap-r1",
                    user="Generate story out.txt",
                    feedback="Fix story opening",
                    files={"data.txt": "story=1", "out.txt": None},
                ),
                propose_r1,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-overlap-r1",
            )
            assert prep1["status"] == "deferred" and prep1["reason"] == "current_replay_not_approved"
            assert prep1["ordered_case_ids"] == ["v1-formal"]
            d1_id = prep1["replay_draft_id"]

            # v2-story was NOT auto-archived or deleted!
            m_before = manifest.read_text(encoding="utf-8")
            assert any(c["id"] == "v2-story" and not c.get("archived") for c in json.loads(m_before)["cases"])

            # Approving D1 while v2-story is still active in validation MUST fail cleanly without mutating state.
            with pytest.raises(ValueError, match="overlaps active validation case v2-story"):
                store.drafts.approve(d1_id, manifest, expected_artifacts={"out.txt": "ok"})
            assert manifest.read_text(encoding="utf-8") == m_before
            assert store.drafts.get(d1_id)["review"]["status"] == "pending"

            # Manual draft overlapping active protected validation case v1-formal is also rejected loudly!
            prot_draft = build_replay_draft(
                tmp_path,
                _replay_evidence(
                    "turn-hit-prot-manual",
                    user="Formal report prompt",
                    files={"formal.txt": "f=1", "out.txt": None},
                ),
                skill_id="writer",
            )
            store.drafts.save(prot_draft)
            with pytest.raises(ValueError, match="overlaps protected validation case v1-formal"):
                store.drafts.approve(prot_draft["id"], manifest, expected_artifacts={"out.txt": "ok"})
            store.drafts.set_status(prot_draft["id"], "rejected")

            # Maintainer explicitly retires v2-story's holdout status via archive_manifest_case, then approves & resumes.
            archive_manifest_case(manifest, "v2-story")
            approved1 = store.drafts.approve(d1_id, manifest, expected_artifacts={"out.txt": "ok"})
            assert approved1["status"] == "registered"

            res1 = await store.resume_draft(d1_id, gate, permission_mode="acceptEdits")
            assert res1["status"] == "updated", res1
            assert res1["version"] == "1.0.1"
            assert res1["ordered_case_ids"] == ["v1-formal"]

            # Round 2: completely unrelated task MUST evolve cleanly with NO validation_development_overlap stall!
            prep2 = await store.maintain(
                _replay_evidence(
                    "turn-overlap-r2",
                    user="Generate unrelated summary out.txt",
                    feedback="Fix summary format",
                    files={"summary.txt": "s=2", "out.txt": None},
                ),
                propose_r2,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-overlap-r2",
            )
            assert prep2["status"] == "deferred" and prep2["reason"] == "current_replay_not_approved", prep2
            assert prep2["ordered_case_ids"] == ["v1-formal"]
            d2_id = prep2["replay_draft_id"]

            store.drafts.approve(d2_id, manifest, expected_artifacts={"out.txt": "ok"})
            res2 = await store.resume_draft(d2_id, gate, permission_mode="acceptEdits")
            assert res2["status"] == "updated", res2
            assert res2["version"] == "1.0.2"
            assert len(res2["validation_report"]["development_per_case"]) == 2
            assert [r["id"] for r in res2["validation_report"]["per_case"]] == ["v1-formal"]
        finally:
            await rt.close()

    asyncio.run(run())
