"""Closing regression tests for Weyra skill evolution P0/P1/P2 invariants.

Covers the 4 confirmed issues on baseline f198122 plus approval/resume lifecycle,
strict gate enforcement, capacity limits, and SkillLearnBench telemetry parsing.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from benchmarks.skills_eval.public_adapters import (
    SKILLLEARNBENCH_PILOT_SPLIT,
    SkillLearnBenchAdapter,
    classify_pilot_trial_outcome,
    summarize_e2e_paired_trials,
)
from weyra.agent import Agent
from weyra.contracts import ModelInfo, ModelResponse, ToolCall, Usage
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.skill_evolution import EvolutionStore
from weyra.skill_judge import (
    MAX_DEV_CASES_PER_SKILL,
    MAX_VAL_CASES_PER_SKILL,
    SkillValidationGate,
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


def _arm_result(snapshot, case, *, passed: bool) -> dict:
    expected = case.get("expected_artifacts", {})
    is_null = snapshot.metadata.get("__null_baseline__") is True
    expected_hash = None if is_null else snapshot.content_hash
    return {
        "passed": passed,
        "hard_failures": 0,
        "final": "ok" if passed else "",
        "artifacts": {p: (c if passed else None) for p, c in expected.items()},
        "hard_checks": [
            {"name": n, "passed": True}
            for n in ("preserve_inputs", "no_extra_outputs", "complete_run", "skill_bundle_unchanged")
        ],
        "correctness_checks": [
            {"name": n, "passed": passed}
            for n in ("required_outputs", "expected_exact_artifacts", "expected_artifacts")
        ],
        "execution_status": "completed",
        "attribution_valid": True,
        "attribution": {
            "valid": True,
            "expected_hash": expected_hash,
            "loaded_hash": expected_hash,
        },
    }


def _replay_evidence(turn_id: str = "turn-1", *, user: str = "Generate out.txt", feedback: str = "Fix formatting.") -> dict:
    return {
        "turn_id": turn_id,
        "user": user,
        "assistant": "Wrong output.",
        "feedback": feedback,
        "feedback_source": "session_followup",
        "skill_id": "writer",
        "replay": {
            "turn_id": turn_id,
            "complete": True,
            "reason": "",
            "files": {"data.txt": "raw=1", "out.txt": None},
            "written_paths": ["out.txt"],
        },
    }


# ---------------------------------------------------------------------------
# 1. Repro Issue 1: Current turn feedback cannot publish before replay approval
#    (0 validation calls during background prepare)
# ---------------------------------------------------------------------------

def test_issue1_current_feedback_defers_with_zero_validation_until_replay_approved(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline instructions.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def fail_if_validated(*args, **kwargs):
        pytest.fail("Validation must NOT run before current replay draft is approved")

    async def propose(_):
        return {
            "action": "apply",
            "name": "writer",
            "reasoning": "Fix formatting",
            "edits": [{"op": "append", "content": "Always output ok."}],
        }

    async def run():
        monkeypatch.setattr(gate, "evaluate", fail_if_validated)
        try:
            res = await store.maintain(
                _replay_evidence(),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-issue1",
            )
            assert res["status"] == "deferred"
            assert res["reason"] == "current_replay_not_approved"
            assert res.get("replay_draft_id")
            assert skills.load("writer") == old
            draft = store.drafts.get(res["replay_draft_id"])
            assert draft["review"]["status"] == "pending"
            assert draft["prepared_candidate"]["event_id"] == "ev-issue1"
            assert draft["prepared_candidate"]["proposal_hash"] == res["proposal_hash"]
            assert draft["prepared_candidate"]["window_hash"] == res["window_hash"]
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Repro Issue 2: Ordinary follow-up ("谢谢" -> discard) must NOT save draft
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("capture_failure", [
    "unsupported_tool:run_shell", "context_not_replayable", "missing_replay_snapshot",
])
def test_discard_skips_drafts_but_incomplete_capture_keeps_feedback(tmp_path, capture_failure):
    _write_skill(tmp_path, "writer", "Baseline instructions.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def discard(_):
        return {"action": "discard", "reason": "Polite acknowledgement, not a durable rule."}

    async def propose_apply(_):
        return {
            "action": "apply",
            "name": "writer",
            "edits": [{"op": "append", "content": "Rule."}],
        }

    async def run():
        try:
            res_thanks = await store.maintain(
                _replay_evidence("turn-thanks", feedback="谢谢"),
                discard,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert res_thanks["status"] == "discarded"
            assert store.drafts.list() == []

            secret = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signature123"
            fallback_secret = "skippedCamelCase123"
            non_replayable = _replay_evidence(
                "turn-feedback", feedback=f"Fix script. {secret} accessToken={fallback_secret}",
            )
            if capture_failure == "missing_replay_snapshot":
                non_replayable.pop("replay")
            else:
                non_replayable["replay"].update(complete=False, reason=capture_failure)
            before = manifest.read_bytes()
            res_nr = await store.maintain(
                non_replayable,
                propose_apply,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert res_nr["status"] == "deferred"
            assert res_nr["reason"] == "current_replay_not_approved"
            draft = store.drafts.get(res_nr["replay_draft_id"])
            assert draft["reason"] == capture_failure
            assert draft["replayable"] is False
            assert draft["source_turn_id"] == "turn-feedback"
            assert draft["observation_id"].startswith("obs_")
            assert draft["case"]["files"] == {}
            assert draft["feedback_summary"].startswith("Fix script. [REDACTED]")
            assert fallback_secret not in draft["feedback_summary"]
            assert secret not in (store.root / "evidence.jsonl").read_text(encoding="utf-8")
            assert fallback_secret not in (store.root / "evidence.jsonl").read_text(encoding="utf-8")
            assert manifest.read_bytes() == before
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Repro Issue 3: Window & draft capacity limits (2 dev, 4 val, 10/100 drafts)
#    and protected cases never silently skipped on overflow
# ---------------------------------------------------------------------------

def test_issue3_window_overflow_defers_without_dropping_protected_cases(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    # 4 affected + 1 protected = 5 active validation cases (> MAX_VAL_CASES_PER_SKILL=4)
    cases = [_scoped_case(f"a{i}", "writer", role="affected") for i in range(4)]
    cases.append(_scoped_case("p1", "writer", role="protected"))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": cases}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def fail_propose(_):
        pytest.fail("Optimizer must not run when active validation window exceeds capacity")

    async def run():
        try:
            plan = gate.resolve_plan("writer")
            assert plan.reason.startswith("validation_window_limit_exceeded")
            # Protected case must NOT be silently dropped!
            assert any(c["id"] == "p1" and c["role"] == "protected" for c in plan.cases)
            assert len(plan.cases) == 5

            res = await store.maintain(
                {"skill_id": "writer"},
                fail_propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
            )
            assert res["status"] == "deferred"
            assert res["reason"].startswith("validation_window_limit_exceeded")

            # Archive one affected case -> drops to 4 active cases (3 affected + 1 protected) -> unblocked!
            archive_manifest_case(manifest, "a3")
            plan_after = gate.resolve_plan("writer")
            assert plan_after.reason == ""
            assert len(plan_after.cases) == MAX_VAL_CASES_PER_SKILL
            assert any(c["id"] == "p1" for c in plan_after.cases)
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Repro Issue 4: Programmatic arbitrary callback / windowless report blocked
# ---------------------------------------------------------------------------

def test_issue4_legacy_callback_and_windowless_report_blocked_at_all_publication_entries(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    rt, _, _ = _offline_runtime()

    async def rogue_callback(baseline, candidate, context=None):
        return {
            "approved": True,
            "baseline": baseline.identity(),
            "candidate_identity": candidate.identity(),
            "manifest_hash": "a" * 64,
            "old": {"successes": 0, "hard_failures": 0, "score": 0.0},
            "candidate": {"successes": 1, "hard_failures": 0, "score": 1.0},
            "per_case": [{"id": "fake", "old": {"passed": False, "hard_failures": 0}, "candidate": {"passed": True, "hard_failures": 0}}],
        }

    async def propose(_):
        pytest.fail("Arbitrary callback must be blocked BEFORE calling optimizer")

    # 1. Agent constructor rejects arbitrary callback or unscoped gate
    with pytest.raises((TypeError, ValueError), match="SkillValidationGate|scoped"):
        Agent(tmp_path, rt, enable_memory=False, enable_evolution=True, evolution_validation_gate=rogue_callback)

    legacy_gate = SkillValidationGate(
        rt, Budget(), {"cases": [{"id": "legacy", "prompt": "p", "files": {}, "expected_artifacts": {"a.txt": "1"}}]}
    )
    with pytest.raises(ValueError, match="scoped"):
        Agent(tmp_path, rt, enable_memory=False, enable_evolution=True, evolution_validation_gate=legacy_gate)

    async def run():
        try:
            # 2. EvolutionStore.maintain() rejects arbitrary callback & unscoped gate BEFORE proposing
            r_cb = await store.maintain(
                {"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=rogue_callback
            )
            assert r_cb["status"] == "rejected"
            assert "SkillValidationGate" in r_cb["reason"]

            r_leg = await store.maintain(
                {"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=legacy_gate
            )
            assert r_leg["status"] == "rejected"
            assert "scoped" in r_leg["reason"]

            # 3. validate_annotation() rejects arbitrary callback
            r_ann = await store.validate_annotation(old, {"B1": 0}, rogue_callback)
            assert r_ann["status"] in {"rejected", "conflict"}

            # 4. _commit() directly rejects validated publication without a frozen ReplayWindow plan
            cand = store.apply(
                "writer", [{"op": "append", "content": "Edit."}],
                base_hash=old.content_hash, permission_mode="acceptEdits", _prepare_only=True,
            )
            with pytest.raises(ValueError, match="frozen|window"):
                store._commit(old, cand, "ev-direct", "reason", "validated", decision={}, report={"approved": True})
            assert skills.load("writer") == old
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Full P0 Lifecycle: Prepare -> Approve -> Resume (0 optimizer calls,
#    actual replay repair required, old-already-passed defers, idempotent resume,
#    drift/tamper/interrupted-approval rejection)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reconstruct", [False, True])
def test_resume_requires_actual_replay_repair_zero_optimizer_and_is_idempotent(
    tmp_path, monkeypatch, reconstruct,
):
    import os

    import weyra.skill_evolution as evolution

    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [
        _scoped_case("v1", "writer", files={"./in.txt": "ID-1 | ACTIVE"}),
    ]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    propose_calls = 0

    async def propose(_):
        nonlocal propose_calls
        propose_calls += 1
        return {
            "action": "apply",
            "name": "writer",
            "reasoning": "Add output format",
            "edits": [{"op": "append", "content": "Output ok."}],
        }

    async def run():
        try:
            # Step 1: Prepare candidate (1 optimizer call, 0 validation calls)
            evidence = _replay_evidence("turn-r1")
            if reconstruct:
                evidence["replay"].update(complete=False, reason="unsupported_tool:run_shell")
            prep = await store.maintain(
                evidence,
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-resume-1",
            )
            assert prep["status"] == "deferred" and prep["reason"] == "current_replay_not_approved"
            assert propose_calls == 1
            draft_id = prep["replay_draft_id"]

            # Step 2: Resuming BEFORE approval defers with 0 executions
            pre_resume = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert pre_resume["status"] == "deferred"
            assert pre_resume["reason"] == "current_replay_not_approved"

            # Step 3: Maintainer approves draft via ReplayDraftStore.approve() (0 model calls)
            before = manifest.read_bytes()
            pending = store.drafts.get(draft_id)
            options = {"expected_artifacts": {"out.txt": "ok"}}
            if reconstruct:
                with pytest.raises(ValueError, match="reconstruction"):
                    store.drafts.approve(draft_id, manifest, **options)
                independent = _scoped_case("v1", "writer")
                duplicate = {"prompt": independent["prompt"], "files": independent["files"]}
                with pytest.raises(ValueError, match="overlaps validation case v1"):
                    store.drafts.approve(draft_id, manifest, reconstruction=duplicate, **options)
                unsafe = {"prompt": "Generate out.txt.", "files": {"../data.txt": "raw=1"}}
                with pytest.raises(ValueError, match="path"):
                    store.drafts.approve(draft_id, manifest, reconstruction=unsafe, **options)
                collision = {"prompt": "Generate out.txt.", "files": {"a": "file", "a/b": "child"}}
                with pytest.raises(ValueError, match="path"):
                    store.drafts.approve(draft_id, manifest, reconstruction=collision, **options)
                reconstruction = {"prompt": "Generate out.txt from data.txt.", "files": {"data.txt": "raw=1"}}
                with pytest.raises(ValueError, match="acceptance criteria"):
                    store.drafts.approve(draft_id, manifest, reconstruction=reconstruction)
                assert manifest.read_bytes() == before
                assert store.drafts.get(draft_id) == pending
                options["reconstruction"] = reconstruction
            approved = store.drafts.approve(draft_id, manifest, **options)
            assert approved["status"] == "registered"
            assert approved["case"]["replay_kind"] == ("reconstructed" if reconstruct else "captured")
            assert approved["case"]["source_turn_id"] == "turn-r1"
            assert approved["draft"]["prepared_candidate"] == pending["prepared_candidate"]
            assert store.drafts.approve(draft_id, manifest, **options)["status"] == "duplicate"

            # Step 4a: If OLD already passes the current replay case, resume MUST DEFER!
            async def exec_old_already_passes(snap, case, context=None):
                passed = True if case["id"] == draft_id else (snap != old)
                return _arm_result(snap, case, passed=passed)

            monkeypatch.setattr(gate, "_execute_case", exec_old_already_passes)
            res_old_pass = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_old_pass["status"] == "deferred"
            assert res_old_pass["reason"] == "current_replay_baseline_already_passed"
            assert skills.load("writer") == old
            assert propose_calls == 1  # Still 0 extra optimizer calls!

            # Step 4b: Real repair (old fails replay & v1, candidate passes both) -> PUBLISHES!
            # Clear cache so the new executor mock runs cleanly
            gate._validation_cache = {}

            async def exec_real_repair(snap, case, context=None):
                return _arm_result(snap, case, passed=(snap != old))

            monkeypatch.setattr(gate, "_execute_case", exec_real_repair)
            original_atomic = evolution.atomic

            def checked_atomic(path, data, **kwargs):
                if Path(path) == old.path and os.name != "nt":
                    import fcntl
                    for lock_path in (store.drafts.root / ".drafts.lock", manifest.parent / ".manifest.lock"):
                        with lock_path.open("rb") as lock:
                            with pytest.raises(BlockingIOError):
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                original_atomic(path, data, **kwargs)

            monkeypatch.setattr(evolution, "atomic", checked_atomic)
            res_pub = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_pub["status"] == "updated"
            assert res_pub["version"] == "1.0.1"
            assert skills.load("writer").version == "1.0.1"
            assert propose_calls == 1  # Zero optimizer calls during resume!

            # Step 5: Repeated resume is idempotent (returns completed record with 0 validation calls)
            async def fail_eval(*args, **kwargs):
                pytest.fail("Idempotent repeated resume must not re-run validation")

            monkeypatch.setattr(gate, "evaluate", fail_eval)
            res_again = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res_again["status"] == "updated"
            assert res_again["version"] == "1.0.1"
            assert res_again["event_id"] == "ev-resume-1"
        finally:
            await rt.close()

    asyncio.run(run())


def test_resume_defers_on_interrupted_approval_drift_and_tamper(tmp_path):
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-drift"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-drift",
            )
            draft_id = prep["replay_draft_id"]

            # Simulate interrupted approval: case is already written to manifest,
            # but draft JSON still has review.status == "pending"!
            raw_draft = store.drafts.get(draft_id)
            interrupted_case = {**raw_draft["case"], "expected_artifacts": {"out.txt": "ok"}}
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            mdata["cases"].append(interrupted_case)
            manifest.write_text(json.dumps(mdata), encoding="utf-8")

            r_int = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_int["status"] == "deferred"
            assert r_int["reason"] == "approval_not_finalized"

            # Now properly finalize approval
            store.drafts.approve(
                draft_id, manifest, split="development", role="affected", expected_artifacts={"out.txt": "ok"}
            )

            # Mutate the approved case in manifest -> approved_case_drifted -> defer!
            mdata2 = json.loads(manifest.read_text(encoding="utf-8"))
            for c in mdata2["cases"]:
                if c["id"] == draft_id:
                    c["expected_artifacts"] = {"out.txt": "TAMPERED"}
            manifest.write_text(json.dumps(mdata2), encoding="utf-8")
            r_case_drift = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_case_drift["status"] == "deferred"
            assert r_case_drift["reason"] == "approved_case_drifted"

            # Restore approved case, then change validation window -> validation_window_drifted -> defer!
            for c in mdata2["cases"]:
                if c["id"] == draft_id:
                    c["expected_artifacts"] = {"out.txt": "ok"}
            mdata2["cases"].append(_scoped_case("v2", "writer"))
            manifest.write_text(json.dumps(mdata2), encoding="utf-8")
            r_win_drift = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_win_drift["status"] == "deferred"
            assert r_win_drift["reason"] == "validation_window_drifted"

            # Restore validation window, then change gate metric -> scoring_config_drifted -> defer!
            mdata2["cases"] = [c for c in mdata2["cases"] if c["id"] != "v2"]
            manifest.write_text(json.dumps(mdata2), encoding="utf-8")
            gate_mixed = SkillValidationGate(rt, Budget(), manifest, gate_metric="mixed")
            r_metric_drift = await store.resume_draft(draft_id, gate_mixed, permission_mode="acceptEdits")
            assert r_metric_drift["status"] == "deferred"
            assert r_metric_drift["reason"] == "scoring_config_drifted"

            # Tamper baseline skill on disk -> baseline_drifted -> defer!
            skill_path = skills.load("writer").path
            skill_path.write_text(skill_path.read_text(encoding="utf-8") + "\nExternal edit.\n", encoding="utf-8")
            r_base_drift = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert r_base_drift["status"] == "deferred"
            assert r_base_drift["reason"] == "baseline_drifted"
        finally:
            await rt.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. P1 Draft Dedup, Approval Cap, Archived Exclusion, and CLI subcommands
# ---------------------------------------------------------------------------

def test_p1_draft_dedup_capacity_and_cli_list_approve(tmp_path, capsys):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")

    # 1. Identical (skill_id, input_fingerprint, feedback_summary) pending draft is reused across turns
    d1 = build_replay_draft(tmp_path, _replay_evidence("turn-a", feedback="Fix spacing"), skill_id="writer")
    d2 = build_replay_draft(tmp_path, _replay_evidence("turn-b", feedback="Fix spacing"), skill_id="writer")
    _, created1, saved1 = store.drafts.save_or_reuse(d1)
    _, created2, saved2 = store.drafts.save_or_reuse(d2)
    assert created1 is True and created2 is False
    assert saved2["id"] == saved1["id"]
    assert len(store.drafts.list(status="pending")) == 1

    # 2. Approving d1 must NOT auto-authorize new feedback on the same input later!
    store.drafts.approve(saved1["id"], manifest, split="development", expected_artifacts={"out.txt": "ok"})
    d3 = build_replay_draft(tmp_path, _replay_evidence("turn-c", feedback="Fix spacing"), skill_id="writer")
    _, created3, saved3 = store.drafts.save_or_reuse(d3)
    assert created3 is True and saved3["id"] != saved1["id"]
    assert saved3["review"]["status"] == "pending"

    # 3. Development case limit (MAX_DEV_CASES_PER_SKILL=2): adding a 3rd distinct dev case
    #    must fail WITHOUT mutating manifest or draft!
    d4 = build_replay_draft(tmp_path, _replay_evidence("turn-d", user="Second task"), skill_id="writer")
    store.drafts.save(d4)
    store.drafts.approve(d4["id"], manifest, split="development", expected_artifacts={"out.txt": "ok2"})

    d5 = build_replay_draft(tmp_path, _replay_evidence("turn-e", user="Third task"), skill_id="writer")
    store.drafts.save(d5)
    manifest_before = manifest.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="development.*limit"):
        store.drafts.approve(d5["id"], manifest, split="development", expected_artifacts={"out.txt": "ok3"})
    assert manifest.read_text(encoding="utf-8") == manifest_before
    assert store.drafts.get(d5["id"])["review"]["status"] == "pending"

    # 4. Archiving d4 from manifest makes room for d5; CLI approve works with 0 model calls!
    archive_manifest_case(manifest, d4["id"])
    rc_list = replay_cli_main(["list", "--project", str(tmp_path), "--skill", "writer"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(item["id"] == d5["id"] for item in listed["drafts"])

    rc_approve = replay_cli_main([
        "approve",
        "--project", str(tmp_path),
        "--draft-id", d5["id"],
        "--manifest", str(manifest),
        "--expected-artifacts-json", '{"out.txt": "ok3"}',
    ])
    assert rc_approve == 0
    approved_out = json.loads(capsys.readouterr().out)
    assert approved_out["status"] == "registered"
    assert store.drafts.get(d5["id"])["review"]["status"] == "approved"

    # 5. Per-skill pending draft cap (10) & rejected/archived drafts exit active count
    for idx in range(MAX_PENDING_DRAFTS_PER_SKILL - 1):  # saved3 is already 1 pending draft
        di = build_replay_draft(tmp_path, _replay_evidence(f"turn-cap-{idx}", user=f"Task {idx}"), skill_id="writer")
        store.drafts.save_or_reuse(di)
    assert len(store.drafts.list(skill_id="writer", status="pending")) == MAX_PENDING_DRAFTS_PER_SKILL
    overflow = build_replay_draft(tmp_path, _replay_evidence("turn-cap-over", user="Task overflow"), skill_id="writer")
    with pytest.raises(ValueError, match="pending.*limit"):
        store.drafts.save_or_reuse(overflow)

    # Rejecting one draft frees a slot
    store.drafts.set_status(saved3["id"], "rejected")
    _, created_ok, _ = store.drafts.save_or_reuse(overflow)
    assert created_ok is True
    assert MAX_PENDING_DRAFTS_PROJECT == 100
    assert MAX_DEV_CASES_PER_SKILL == 2


# ---------------------------------------------------------------------------
# 7. P2 SkillLearnBench Telemetry & Outcome Classification
# ---------------------------------------------------------------------------

def test_p2_skilllearnbench_telemetry_classification_and_summary():
    # Timeout, execution error, missing verdict, passed with known tokens, passed with unknown tokens
    t_timeout = classify_pilot_trial_outcome({"timeout": True}, None)
    assert t_timeout["status"] == "timeout"

    t_exec_err = classify_pilot_trial_outcome({"error": "container crash", "verifier_exit": 1}, None)
    assert t_exec_err["status"] == "execution_error"

    t_missing = classify_pilot_trial_outcome({"verifier_exit": 0}, None)
    assert t_missing["status"] == "missing_verdict"

    t_pass_unknown = classify_pilot_trial_outcome({"verifier_exit": 0, "reward": 1.0}, None)
    assert t_pass_unknown["status"] == "executed"
    assert t_pass_unknown["passed"] is True
    assert t_pass_unknown["token_usage"]["known"] is False

    t_pass_known = classify_pilot_trial_outcome(
        {"verifier_exit": 0, "reward": 1.0},
        {
            "activated_skills": ["offer-letter-generator"],
            "usage": {"total_tokens": 1200, "calls": 3, "cost_cny": "0.02", "known": True},
        },
    )
    assert t_pass_known["status"] == "executed"
    assert t_pass_known["passed"] is True
    assert t_pass_known["skill_loading"]["activated_skills"] == ["offer-letter-generator"]
    assert t_pass_known["token_usage"]["total_tokens"] == 1200

    t_missing_receipts = classify_pilot_trial_outcome(
        {"verifier_exit": 0, "reward": 1},
        {"session_found": False, "usage": {"known": True}},
    )
    assert t_missing_receipts["passed"] is True
    assert t_missing_receipts["skill_loading"]["known"] is False
    assert t_missing_receipts["token_usage"]["total_tokens"] == "unknown"

    summary = summarize_e2e_paired_trials([t_pass_known, t_pass_unknown, t_timeout, t_exec_err, t_missing])
    assert summary["valid_trials"] == 2
    assert summary["passed"] == 2
    assert summary["timeout"] == 1
    assert summary["execution_error"] == 1
    assert summary["missing_verdict"] == 1
    assert summary["unknown_token_trials"] == 4
    assert summary["known_tokens"] == 1200

    # Preflight without repo/docker reports unavailable cleanly (N/A)
    adapter = SkillLearnBenchAdapter()
    assert adapter.preflight()["ready"] is False


def test_foreground_agent_followup_thanks_and_correction_then_cli_resume(tmp_path, monkeypatch, capsys):
    """End-to-end Agent foreground flow: '谢谢' creates 0 drafts; real correction prepares draft with 0 validation."""
    from weyra import config as weyra_config

    _write_skill(tmp_path, "writer", "Old rule.")
    manifest = tmp_path / ".weyra" / "validation" / "cases.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps({"scoped": True, "cases": [_scoped_case("v1", "writer")]}),
        encoding="utf-8",
    )

    # 1. Foreground Agent session with '谢谢' follow-up -> model discards -> 0 drafts, 0 validation calls.
    reg1 = ProviderRegistry()
    reg1.register("offline", ScriptedProvider([
        ModelResponse("Draft output.", usage=Usage(10, 4)),
        ModelResponse("You're welcome!", usage=Usage(10, 4)),
    ]))
    reg1.register("maint", ScriptedProvider([
        ModelResponse(json.dumps({"action": "discard", "reason": "Ordinary thanks"}), usage=Usage(10, 4)),
    ]))
    rt1 = ModelRuntime(reg1, {
        "main": ModelInfo("offline", "scripted", 200000, 1024),
        "evolution": ModelInfo("maint", "scripted", 200000, 1024),
    })
    rt1.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    gate1 = SkillValidationGate(rt1, Budget(), manifest)

    async def fail_eval(*args, **kwargs):
        pytest.fail("Background foreground follow-up must not run validation")

    monkeypatch.setattr(gate1, "evaluate", fail_eval)

    async def run_thanks():
        agent = Agent(
            tmp_path, rt1, permission_mode="acceptEdits", enable_memory=False,
            enable_evolution=True, evolution_validation_gate=gate1, owns_runtime=False,
        )
        try:
            await agent.run_once("/writer Write a note.")
            await agent.run_once("谢谢")
            if agent._background:
                await asyncio.gather(*list(agent._background))
            assert agent.evolution.drafts.list() == []
            assert agent.skills.load("writer").version == "1.0.0"
        finally:
            await agent.close(close_runtime=False)
            await rt1.close()

    asyncio.run(run_thanks())

    # 2. Fresh foreground session with real correction -> stages candidate + pending draft (0 validation calls).
    reg2 = ProviderRegistry()
    reg2.register("offline", ScriptedProvider([
        ModelResponse("Wrong output.", usage=Usage(10, 4)),
        ModelResponse("Noted.", usage=Usage(10, 4)),
    ]))
    reg2.register("maint", ScriptedProvider([
        ModelResponse(json.dumps({
            "action": "apply",
            "name": "writer",
            "reasoning": "Output must match ok",
            "edits": [{"op": "append", "content": "New rule."}],
        }), usage=Usage(10, 4)),
    ]))
    rt2 = ModelRuntime(reg2, {
        "main": ModelInfo("offline", "scripted", 200000, 1024),
        "evolution": ModelInfo("maint", "scripted", 200000, 1024),
    })
    rt2.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
    gate2 = SkillValidationGate(rt2, Budget(), manifest)
    monkeypatch.setattr(gate2, "evaluate", fail_eval)

    async def run_correction():
        agent = Agent(
            tmp_path, rt2, permission_mode="acceptEdits", enable_memory=False,
            enable_evolution=True, evolution_validation_gate=gate2, owns_runtime=False,
        )
        try:
            await agent.run_once("/writer Generate out.txt.")
            await agent.run_once("更正 writer：必须输出 ok。")
            if agent._background:
                await asyncio.gather(*list(agent._background))
            pending = agent.evolution.drafts.list(skill_id="writer", status="pending")
            assert len(pending) == 1
            assert agent.skills.load("writer").version == "1.0.0"
            return pending[0]["id"]
        finally:
            await agent.close(close_runtime=False)
            await rt2.close()

    draft_id = asyncio.run(run_correction())

    # 3. Approve via CLI (0 model calls) and resume via CLI (0 optimizer calls).
    rc_app = replay_cli_main([
        "approve", "--project", str(tmp_path), "--draft-id", draft_id,
        "--manifest", str(manifest), "--expected-artifacts-json", '{"out.txt": "ok"}',
    ])
    assert rc_app == 0
    capsys.readouterr()

    validation_loops = set()

    class _FakeCfg:
        skill_evolution = {"validation_manifest": str(manifest), "gate_metric": "hard"}

        def build_runtime(self):
            rt, _, _ = _offline_runtime()
            close_runtime = rt.close

            async def close():
                assert validation_loops == {asyncio.get_running_loop()}
                await close_runtime()

            monkeypatch.setattr(rt, "close", close)
            return rt

    monkeypatch.setattr(weyra_config, "load_config", lambda _p: _FakeCfg())
    old_snap = SkillStore(tmp_path, skill_dirs=[]).load("writer")

    async def fake_cli_exec(self, snap, case, context=None):
        validation_loops.add(asyncio.get_running_loop())
        return _arm_result(snap, case, passed=(snap != old_snap))

    monkeypatch.setattr(SkillValidationGate, "_execute_case", fake_cli_exec)

    rc_res = replay_cli_main([
        "resume", "--project", str(tmp_path), "--draft-id", draft_id, "--manifest", str(manifest),
    ])
    assert rc_res == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "updated"
    assert out["version"] == "1.0.1"
    assert SkillStore(tmp_path, skill_dirs=[]).load("writer").version == "1.0.1"


# ---------------------------------------------------------------------------
# 8. Closing review regressions (3 P0 + 2 P1 + 1 P2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("revoke_action", ["reject_draft", "archive_case", "development_overlap"])
def test_p0_approval_revoked_or_case_archived_during_validation_blocks_publish(
    tmp_path, monkeypatch, revoke_action
):
    """P0-1: Revoking draft approval or archiving the replay case mid-validation MUST block commit."""
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-mid-revoke"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-mid-revoke",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(
                draft_id, manifest, split="development", role="affected", expected_artifacts={"out.txt": "ok"}
            )
            orig_eval = gate.evaluate

            async def exec_ok(snap, case, context=None):
                return _arm_result(snap, case, passed=(snap != old))

            async def eval_then_revoke(*args, **kwargs):
                report = await orig_eval(*args, **kwargs)
                assert report["approved"] is True
                # Mutate state AFTER validation passed and BEFORE _commit() acquires .publish.lock!
                if revoke_action == "reject_draft":
                    store.drafts.set_status(draft_id, "rejected")
                elif revoke_action == "archive_case":
                    archive_manifest_case(manifest, draft_id)
                else:
                    data = json.loads(manifest.read_bytes())
                    original = data["cases"][0]
                    data["cases"].append({**original, "id": "late-dev", "split": "development", "archived": True})
                    manifest.write_text(json.dumps(data), encoding="utf-8")
                return report

            monkeypatch.setattr(gate, "_execute_case", exec_ok)
            monkeypatch.setattr(gate, "evaluate", eval_then_revoke)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] != "updated"
            if revoke_action == "development_overlap":
                assert "validation_development_overlap" in res["reason"]
                assert "v1" in res["reason"] and "late-dev" in res["reason"]
            assert skills.load("writer") == old
            assert skills.load("writer").version == "1.0.0"
        finally:
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize("archived", [False, True])
def test_historical_development_overlap_is_deferred_before_optimizer(tmp_path, archived):
    _write_skill(tmp_path, "writer", "Baseline.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    validation = _scoped_case("v1", "writer", role="protected", files={"./in.txt": "ID-1 | ACTIVE"})
    history = {
        **validation, "id": "history", "split": "development", "archived": archived,
        "files": {"in.txt": "ID-1 | ACTIVE"},
    }
    history["task"] = "  " + history.pop("prompt") + "  "
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), {"cases": [
        _scoped_case("v2", "writer"), validation, history,
        _scoped_case("other", "other", split="development", prompt=validation["prompt"]),
    ]})
    eligible = gate.resolve_plan(None)
    assert eligible.reason == "validation_development_overlap:v1/history"

    unrelated = SkillValidationGate(rt, Budget(), {"cases": [
        *gate.cases, _scoped_case("new", "future-skill"),
    ]})
    assert [case["id"] for case in unrelated.resolve_plan(None).cases] == ["new"]

    async def optimize(_):
        pytest.fail("Independent validation overlap must defer before optimization")

    async def run():
        try:
            result = await store.maintain(
                _replay_evidence(), optimize, permission_mode="acceptEdits", validation_gate=gate,
            )
            assert result["status"] == "deferred"
            assert "validation_development_overlap" in result["reason"]
            assert "v1" in result["reason"] and "history" in result["reason"]
            assert "other" not in result["reason"]
        finally:
            await rt.close()

    asyncio.run(run())


def test_cli_reconstruction_can_retry_after_receipt_write_fails(tmp_path, monkeypatch, capsys):
    import weyra.skill_replay as replay

    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    evidence = _replay_evidence("original-feedback")
    evidence.pop("replay")
    draft = build_replay_draft(tmp_path, evidence, skill_id="writer")
    draft_path, _ = store.drafts.save(draft)
    fixture = tmp_path / "reconstruction.json"
    fixture.write_text(json.dumps({"prompt": "Reply with the agreed format.", "files": {}}), encoding="utf-8")
    command = [
        "approve", "--project", str(tmp_path), "--manifest", str(manifest),
        "--draft-id", draft["id"], "--reconstruction-json", str(fixture),
        "--criteria", "Reply only with the agreed format.",
    ]
    atomic = replay.atomic

    def fail_receipt(path, data, **kwargs):
        if path == draft_path:
            raise OSError("simulated receipt write failure")
        return atomic(path, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(replay, "atomic", fail_receipt)
        assert replay_cli_main(command) == 2
        assert "simulated receipt write failure" in capsys.readouterr().err
    assert store.drafts.get(draft["id"])["review"]["status"] == "pending"
    assert replay_cli_main(command) == 0
    approved = json.loads(capsys.readouterr().out)
    assert approved["status"] == "duplicate"
    assert approved["case"]["replay_kind"] == "reconstructed"
    assert approved["case"]["source_turn_id"] == "original-feedback"
    assert [case["id"] for case in json.loads(manifest.read_bytes())["cases"]] == ["v1", draft["id"]]


def test_missing_capture_keeps_session_turn_and_reconstructed_task_can_publish(tmp_path, monkeypatch):
    _write_skill(tmp_path, "writer", "Baseline.")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    responses = [ModelResponse("Original answer.", usage=Usage(10, 5))]
    for index, output in enumerate(("wrong", "ok", "wrong", "ok")):
        responses.extend((
            ModelResponse("", tool_calls=(
                ToolCall(f"write-{index}", "write_file", {"path": "out.txt", "content": output}),
            ), usage=Usage(10, 5)),
            ModelResponse("Finished.", usage=Usage(10, 5)),
        ))
    rt, main, judge = _offline_runtime(responses)
    rt.skill_evolution = {"validation_manifest": manifest}
    agent = Agent(
        tmp_path, rt, permission_mode="acceptEdits", enable_memory=False, enable_evolution=True,
    )
    run_turn = agent._run_turn

    async def run_without_capture(*args, **kwargs):
        result = await run_turn(*args, **kwargs)
        agent._last_replay_snapshot = None
        return result

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Write ok."}]}

    async def run():
        try:
            monkeypatch.setattr(agent, "_run_turn", run_without_capture)
            await agent.run_once("/writer Generate the project output.")
            evidence = agent.session.latest("pending_window")
            turn_id = agent.session.latest("turn_end")["turn_id"]
            assert evidence["turn_id"] == turn_id
            assert "replay" not in evidence
            store = agent.evolution
            gate = agent.evolution_validation_gate
            prepared = await store.maintain(
                {**evidence, "feedback": "Use the required format.", "feedback_source": "session_followup"},
                propose, permission_mode="acceptEdits", validation_gate=gate,
            )
            assert prepared["reason"] == "current_replay_not_approved"
            assert len(main.requests) == 1
            draft_id = prepared["replay_draft_id"]
            approved = store.drafts.approve(
                draft_id, manifest,
                reconstruction={"prompt": "Write the formatted result to out.txt.", "files": {}},
                expected_artifacts={"out.txt": "ok"},
            )
            assert approved["case"]["source_turn_id"] == turn_id
            result = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert result["status"] == "updated", result
            assert agent.skills.load("writer").content_hash == prepared["candidate_hash"]
            assert len(main.requests) == 9
            assert judge.requests == []
        finally:
            await agent.close()

    asyncio.run(run())


def test_p0_resume_rejects_tampered_candidate_and_draft_metadata_when_proposal_intact(tmp_path, monkeypatch):
    """P0-2: Mutating staged candidate bytes + draft metadata in sync while proposal stays intact MUST be blocked."""
    import hashlib

    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("v1", "writer")]}), encoding="utf-8")
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Original fix."}]}

    async def fail_eval(*args, **kwargs):
        pytest.fail("Tampered candidate must be blocked before validation runs")

    async def run():
        try:
            prep = await store.maintain(
                _replay_evidence("turn-cand-tamper"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-cand-tamper",
            )
            draft_id = prep["replay_draft_id"]
            store.drafts.approve(
                draft_id, manifest, split="development", role="affected", expected_artifacts={"out.txt": "ok"}
            )
            # Tamper BOTH the staged candidate bytes AND draft.prepared_candidate metadata in sync!
            draft_path = store.drafts._path(draft_id)
            draft_doc = json.loads(draft_path.read_text(encoding="utf-8"))
            cand_path = Path(draft_doc["prepared_candidate"]["candidate_path"])
            tampered_raw = cand_path.read_bytes().replace(b"Original fix.", b"SUBSTITUTED PAYLOAD.")
            cand_path.write_bytes(tampered_raw)
            tampered_hash = hashlib.sha256(tampered_raw).hexdigest()
            draft_doc["prepared_candidate"]["candidate_bytes_hash"] = tampered_hash
            draft_doc["prepared_candidate"]["candidate_identity"]["content_hash"] = tampered_hash
            draft_path.write_text(json.dumps(draft_doc, ensure_ascii=False, indent=2), encoding="utf-8")

            monkeypatch.setattr(gate, "evaluate", fail_eval)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] == "conflict"
            assert skills.load("writer") == old
            assert skills.load("writer").version == "1.0.0"
        finally:
            await rt.close()

    asyncio.run(run())


def test_p0_validate_annotation_rejects_foreign_gate_window(tmp_path, monkeypatch):
    """P0-3: validate_annotation MUST reject a ReplayWindow generated by a different gate/manifest."""
    from weyra.skilldiff_vendor import split_items

    _write_skill(tmp_path, "annotate-me", "- Preserve input.\n\nVerify totals.\n")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("annotate-me")
    coverage = dict.fromkeys((item["id"] for item in split_items(old.raw.decode())), 0)
    rt, _, _ = _offline_runtime()

    # Real gate's manifest has NO matching cases for annotate-me.
    real_gate = SkillValidationGate(rt, Budget(), {"scoped": True, "cases": [_scoped_case("other", "other-skill")]})
    assert real_gate.resolve_plan("annotate-me").reason == "no_matching_validation_cases"

    # Foreign gate has a matching case for annotate-me.
    foreign_gate = SkillValidationGate(rt, Budget(), {"scoped": True, "cases": [_scoped_case("f1", "annotate-me")]})
    foreign_plan = foreign_gate.resolve_plan("annotate-me")
    assert not foreign_plan.reason

    async def fake_exec(snap, case, context=None):
        return _arm_result(snap, case, passed=bool(snap.focus_items))

    async def run():
        monkeypatch.setattr(real_gate, "_execute_case", fake_exec)
        try:
            res = await store.validate_annotation(old, coverage, real_gate, plan=foreign_plan)
            assert res["status"] == "conflict"
            assert "gate" in res["reason"].lower() or "window" in res["reason"].lower()
            assert skills.load("annotate-me") == old
        finally:
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize("existing_draft", [None, "same_turn", "other_turn", "failed_audit"])
def test_p1_duplicate_feedback_reuse_and_seen_task_copy_in_manifest_resume_cleanly(
    tmp_path, monkeypatch, existing_draft,
):
    """P1-1: Duplicate feedback reuses pending candidate intact; seen-task copy in manifest does not drift."""
    _write_skill(tmp_path, "writer", "Baseline.")
    skills = SkillStore(tmp_path, skill_dirs=[])
    store = EvolutionStore(skills)
    old = skills.load("writer")
    # Manifest contains BOTH a copy of the original task (prompt="Generate out.txt", files={"data.txt": "raw=1"})
    # AND an independent validation case "v2".
    seen_copy_case = {
        "id": "v-copy-of-seen",
        "skill_id": "writer",
        "role": "affected",
        "split": "validation",
        "prompt": "Generate out.txt",
        "files": {"data.txt": "raw=1"},
        "expected_artifacts": {"out.txt": "ok"},
    }
    manifest = tmp_path / "cases.json"
    manifest.write_text(
        json.dumps({"cases": [seen_copy_case, _scoped_case("v2", "writer")]}),
        encoding="utf-8",
    )
    rt, _, _ = _offline_runtime()
    gate = SkillValidationGate(rt, Budget(), manifest)

    async def propose(_):
        return {"action": "apply", "name": "writer", "edits": [{"op": "append", "content": "Fix."}]}

    async def exec_ok(snap, case, context=None):
        return _arm_result(snap, case, passed=(snap != old))

    async def run():
        try:
            if existing_draft in {"same_turn", "other_turn"}:
                source_turn = "turn-dup-1" if existing_draft == "same_turn" else "turn-legacy"
                legacy = build_replay_draft(
                    tmp_path, _replay_evidence(source_turn, feedback="Same fix"), skill_id="writer",
                )
                legacy["case"].pop("replay_kind")
                for key in ("observation_id", "observation_case_id", "description"):
                    legacy.pop(key)
                store.drafts.save(legacy)
            if existing_draft == "failed_audit":
                original_record = store._record

                def fail_staging(name, event):
                    if event.get("reason") == "current_replay_not_approved":
                        raise OSError("staging audit unavailable")
                    original_record(name, event)

                with monkeypatch.context() as patch:
                    patch.setattr(store, "_record", fail_staging)
                    result = await store.maintain(
                        _replay_evidence("turn-dup-1", feedback="Same fix"),
                        propose, permission_mode="acceptEdits", validation_gate=gate,
                        event_id="ev-dup-1",
                    )
                    assert result["status"] == "deferred"
                    assert store.drafts.list() == []
                    assert list((store.root / "candidates").glob("*.md")) == []

            # First occurrence in turn-dup-1 creates pending draft + staged candidate.
            p1 = await store.maintain(
                _replay_evidence("turn-dup-1", feedback="Same fix"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-dup-1",
            )
            assert p1["status"] == "deferred" and p1["reason"] == "current_replay_not_approved"
            assert p1["ordered_case_ids"] == ["v2"]  # seen_copy_case excluded!
            draft_id = p1["replay_draft_id"]

            # Second identical occurrence in turn-dup-2 reuses the existing draft & prepared_candidate intact!
            p2 = await store.maintain(
                _replay_evidence("turn-dup-2", feedback="Same fix"),
                propose,
                permission_mode="acceptEdits",
                validation_gate=gate,
                event_id="ev-dup-2",
            )
            assert p2["status"] == "deferred" and p2["replay_draft_id"] == draft_id
            draft_after = store.drafts.get(draft_id)
            assert draft_after["source_turn_id"] == "turn-dup-1"
            assert draft_after["prepared_candidate"]["source_turn_id"] == "turn-dup-1"
            assert draft_after["prepared_candidate"]["event_id"] == "ev-dup-1"

            # Approve & resume: must NOT fail with source_turn_id mismatch OR validation_window_drifted!
            store.drafts.approve(
                draft_id, manifest, split="development", role="affected", expected_artifacts={"out.txt": "ok"}
            )
            monkeypatch.setattr(gate, "_execute_case", exec_ok)
            res = await store.resume_draft(draft_id, gate, permission_mode="acceptEdits")
            assert res["status"] == "updated", res
            assert res["version"] == "1.0.1"
            assert res["ordered_case_ids"] == ["v2"]
        finally:
            await rt.close()

    asyncio.run(run())


def test_p1_resume_cli_budget_scope_caps_main_and_skill_judge_at_20000(tmp_path):
    """P1-2: CLI resume budget scope enforces 20,000-token limit across BOTH main and skill_judge calls."""
    from weyra.core.state import BudgetExceeded
    from weyra.session import SessionStore
    from weyra.skill_replay import build_resume_context

    session = SessionStore(project=tmp_path, session_id="resume-budget-test")

    async def run():
        try:
            budget, ctx = build_resume_context(tmp_path, session, "acceptEdits", "draft-budget")
            assert ctx.budget_scope is not None
            with pytest.raises(BudgetExceeded):
                await budget.reserve(20001, purpose="main", scope=ctx.budget_scope)
            with pytest.raises(BudgetExceeded):
                await budget.reserve(20001, purpose="skill_judge", scope=ctx.budget_scope)
            # Shared cap across main + skill_judge: 12000 + 9000 = 21000 > 20000 must fail!
            r1 = await budget.reserve(12000, purpose="main", scope=ctx.budget_scope)
            await budget.settle(r1, 12000)
            with pytest.raises(BudgetExceeded):
                await budget.reserve(9000, purpose="skill_judge", scope=ctx.budget_scope)
            await ctx.close()
        finally:
            session.close()

    asyncio.run(run())


def test_p2_real_telemetry_script_and_upstream_skilllearnbench_failure_classification(tmp_path):
    """P2: Container telemetry script compiles & reads real budget_settlement; classifier handles real upstream fields."""
    import subprocess
    import sys

    from benchmarks.skills_eval.skilllearnbench_runner import collect_weyra_telemetry

    # 1. Run a real offline Agent turn to populate .weyra/state.db with real events & budget_settlement.
    _write_skill(tmp_path, "offer-letter-generator", "Generate offer letters.")
    rt, _, _ = _offline_runtime([ModelResponse("Offer letter done.", usage=Usage(10, 4))])
    agent = Agent(tmp_path, rt, permission_mode="bypassPermissions", enable_memory=False, enable_evolution=False)
    try:
        asyncio.run(agent.run_once("/offer-letter-generator Create offer letter."))
    finally:
        asyncio.run(agent.close())

    # Execute the actual runner script with --collect-telemetry in a fresh subprocess (proves clean compilation & CLI).
    runner_script = Path(__file__).resolve().parents[1] / "benchmarks" / "skills_eval" / "skilllearnbench_runner.py"
    telemetry_out = tmp_path / "out" / "weyra-telemetry.json"
    proc = subprocess.run(
        [sys.executable, str(runner_script), "--collect-telemetry", str(tmp_path), str(telemetry_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    telemetry = json.loads(telemetry_out.read_text(encoding="utf-8"))
    assert telemetry["session_found"] is True
    assert telemetry["activated_skills"] == ["offer-letter-generator"]
    assert telemetry["turn_state"] == "completed"
    assert telemetry["usage"]["known"] is True
    assert telemetry["usage"]["total_tokens"] == 14
    assert telemetry["usage"]["calls"] == 1
    assert telemetry["usage"]["unknown_calls"] == 0

    # Also verify unknown settlement tokens are reported as known=False / "unknown".
    unknown_proj = tmp_path / "unknown_usage"
    unknown_proj.mkdir()
    from weyra.session import SessionStore

    s_unk = SessionStore(project=unknown_proj, session_id="unk-1")
    b_unk = Budget()
    b_unk.attach(s_unk)
    async def settle_unknown():
        res_id = await b_unk.reserve(100, purpose="main")
        await b_unk.settle(res_id, None)
    asyncio.run(settle_unknown())
    s_unk.close()
    unk_telemetry = collect_weyra_telemetry(unknown_proj)
    assert unk_telemetry["usage"]["known"] is False
    assert unk_telemetry["usage"]["total_tokens"] is None
    assert unk_telemetry["usage"]["unknown_calls"] == 1

    # 2. Classify REAL upstream cxcscmu/SkillLearnBench core/eval_runner.py result dictionaries!
    t_agent_timeout = classify_pilot_trial_outcome(
        {"agent_timed_out": True, "agent_exit": None, "verifier_exit": 0, "reward": 0, "passed": False},
        telemetry,
        reward_file_exists=True,
    )
    assert t_agent_timeout["status"] == "timeout"

    t_verifier_timeout = classify_pilot_trial_outcome(
        {"agent_timed_out": False, "agent_exit": 0, "verifier_exit": -1, "reward": 0, "passed": False},
        telemetry,
        reward_file_exists=False,
    )
    assert t_verifier_timeout["status"] == "timeout"

    t_agent_failed = classify_pilot_trial_outcome(
        {"agent_timed_out": False, "agent_exit": 1, "verifier_exit": 0, "reward": 0, "passed": False},
        telemetry,
        reward_file_exists=True,
    )
    assert t_agent_failed["status"] == "execution_error"
    assert t_agent_failed["agent_exit"] == 1

    t_missing_reward = classify_pilot_trial_outcome(
        {"agent_timed_out": False, "agent_exit": 0, "verifier_exit": 1, "reward": 0, "passed": False},
        telemetry,
        reward_file_exists=False,
    )
    assert t_missing_reward["status"] == "missing_verdict"

    t_clean_pass = classify_pilot_trial_outcome(
        {"agent_timed_out": False, "agent_exit": 0, "verifier_exit": 0, "reward": 1, "passed": True},
        telemetry,
        reward_file_exists=True,
    )
    assert t_clean_pass["status"] == "executed"
    assert t_clean_pass["passed"] is True
    assert t_clean_pass["token_usage"]["known"] is True
    assert t_clean_pass["token_usage"]["total_tokens"] == 14

    t_unknown_tokens = classify_pilot_trial_outcome(
        {"agent_timed_out": False, "agent_exit": 0, "verifier_exit": 0, "reward": 1, "passed": True},
        unk_telemetry,
        reward_file_exists=True,
    )
    assert t_unknown_tokens["status"] == "executed"
    assert t_unknown_tokens["token_usage"]["known"] is False
    assert t_unknown_tokens["token_usage"]["total_tokens"] == "unknown"


@pytest.mark.parametrize("draft_change", ["missing", "assertions_changed"])
def test_replay_development_requires_live_approval_receipt(tmp_path, draft_change):
    _write_skill(tmp_path, "writer", "Original.")
    store = EvolutionStore(SkillStore(tmp_path, skill_dirs=[]))
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps({"cases": [_scoped_case("independent", "writer")]}))
    draft = build_replay_draft(tmp_path, _replay_evidence(), skill_id="writer")
    store.drafts.save(draft)
    store.drafts.approve(draft["id"], manifest, expected_artifacts={"out.txt": "ok"})
    if draft_change == "missing":
        store.drafts._path(draft["id"]).unlink()
    else:
        contents = json.loads(manifest.read_text())
        contents["cases"][-1]["expected_artifacts"]["out.txt"] = "different"
        manifest.write_text(json.dumps(contents))

    async def propose(_):
        pytest.fail("Unattested development cases must block proposal generation")

    async def run():
        rt, _, _ = _offline_runtime()
        try:
            gate = SkillValidationGate(rt, Budget(), manifest)
            result = await store.maintain(
                {"skill_id": "writer"}, propose, permission_mode="acceptEdits", validation_gate=gate,
            )
            assert result["reason"] == "approval_not_finalized"
        finally:
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize(("result", "expected"), [
    ({"verifier_exit": 1, "reward": 0}, "execution_error"),
    ({"verifier_exit": 0, "reward": 2}, "missing_verdict"),
    ({"verifier_exit": 0, "reward": 0}, "executed"),
])
def test_native_verifier_status_separates_failure_from_invalid_verdict(result, expected):
    status = classify_pilot_trial_outcome({"agent_exit": 0, **result}, None, reward_file_exists=True)
    assert status["status"] == expected
    assert status["passed"] is (False if expected == "executed" else None)


def test_native_paired_holdout_compares_only_complete_pairs(tmp_path, monkeypatch):
    adapter = SkillLearnBenchAdapter()
    monkeypatch.setattr(adapter, "preflight", lambda: {"ready": True})
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("GH_TOKEN", "fixture")
    roots = {arm: tmp_path / arm for arm in ("baseline", "candidate")}
    for arm, root in roots.items():
        for family in SKILLLEARNBENCH_PILOT_SPLIT:
            skill = root / family / family / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(arm, encoding="utf-8")
    wheel = tmp_path / "weyra-example.whl"
    wheel.write_bytes(b"example wheel")
    received = []

    def native_trial(family, instance, *, model, wheel, trials_dir, skill_dir):
        arm = (skill_dir / family / "SKILL.md").read_text(encoding="utf-8")
        assert model == "model-test"
        assert wheel.read_bytes() == b"example wheel"
        assert skill_dir != roots[arm] / family
        assert trials_dir.name == arm
        received.append((family, instance, arm))
        if (family, instance, arm) == ("github-repo-analytics", "instance-4", "candidate"):
            return {"status": "timeout", "passed": None}
        token_usage = {"known": True, "total_tokens": 10 if arm == "baseline" else 15}
        if (family, instance, arm) == ("offer-letter-generator", "instance-4", "baseline"):
            token_usage = {"known": False, "total_tokens": "unknown"}
        return {"status": "executed", "passed": arm == "candidate", "token_usage": token_usage}

    monkeypatch.setattr(adapter, "run_pilot_trial", native_trial)
    result = adapter.run_paired_holdout(
        model="model-test", wheel=wheel, trials_dir=tmp_path / "trials",
        baseline_root=roots["baseline"], candidate_root=roots["candidate"],
    )
    expected = [
        (family, row["instance"], arm)
        for family, rows in SKILLLEARNBENCH_PILOT_SPLIT.items()
        for row in rows if row["split"] == "test"
        for arm in ("baseline", "candidate")
    ]
    assert received == expected
    assert result["status"] == "partial"
    assert result["planned_pairs"] == 5
    assert result["valid_pairs"] == 4
    assert result["paired_pass_rate"]["baseline"]["numerator"] == 0
    assert result["paired_pass_rate"]["candidate"]["numerator"] == 4
    assert result["paired_pass_rate"]["candidate"]["denominator"] == 4
    assert result["paired_token_usage"] == {"known_pairs": 3, "baseline": 30, "candidate": 45}
    assert result["arms"]["candidate"]["timeout"] == 1
    assert json.loads((Path(result["run_dir"]) / "paired-result.json").read_text()) == result
