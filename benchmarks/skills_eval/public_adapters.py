"""Offline public benchmark adapters & paired gate evaluation for Weyra skill evolution.

All external benchmark adapters live strictly in this offline evaluation layer
and are NEVER mixed into Weyra's online SkillValidationGate.

Upstream pinned references:
1. alibaba/skill-up (commit 4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f):
   `examples/code-stats/evals/cases/exclude-dependencies.yaml`
2. cxcscmu/SkillLearnBench (commit 726e1f79b96b0cb3d729d0e55a1c847e0b5353ae):
   Native task suites (`github-repo-analytics`, `offer-letter-generator`), Docker
   runner, and native task verifiers.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from weyra.contracts import ModelInfo, ModelResponse
from weyra.core.state import Budget
from weyra.model_runtime import ModelRuntime, ProviderRegistry, ScriptedProvider
from weyra.skill_evolution import EvolutionStore
from weyra.skill_judge import SkillValidationGate
from weyra.skills import SkillStore

SKILL_UP_PINNED_COMMIT = "4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f"
SKILLLEARNBENCH_PINNED_COMMIT = "726e1f79b96b0cb3d729d0e55a1c847e0b5353ae"


# ---------------------------------------------------------------------------
# 1. Alibaba skill-up exclude-dependencies.yaml rule-grader smoke adapter
# ---------------------------------------------------------------------------

def run_skill_up_smoke(repo_path: Path | str | None = None) -> dict[str, Any]:
    """Run the pinned YAML through skill-up's original native rule judge."""
    result = {
        "kind": "native_rule_grader_smoke",
        "upstream_repo": "alibaba/skill-up",
        "upstream_commit": SKILL_UP_PINNED_COMMIT,
    }
    if repo_path is None:
        return {**result, "status": "unavailable", "reason": "skill_up_repo_not_configured"}
    checkout = Path(repo_path).resolve()
    go = shutil.which("go")
    if go is None:
        return {**result, "status": "unavailable", "reason": "go_not_found"}
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=checkout, text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], cwd=checkout, text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()
        if head != SKILL_UP_PINNED_COMMIT or dirty:
            return {**result, "status": "unavailable", "reason": "requires_clean_pinned_checkout"}
        bridge = Path(__file__).with_name("skill_up_smoke_test.go").resolve()
        with tempfile.TemporaryDirectory(prefix="weyra-skill-up-") as temp:
            overlay = Path(temp) / "overlay.json"
            overlay.write_text(json.dumps({"Replace": {
                str(checkout / "internal" / "judge" / bridge.name): str(bridge),
            }}), encoding="utf-8")
            run = subprocess.run(
                [go, "test", "-overlay", str(overlay), "./internal/judge", "-run", "^TestWeyraCodeStatsSmoke$", "-v", "-count=1"],
                cwd=checkout, text=True, capture_output=True, timeout=240,
            )
    except (OSError, subprocess.SubprocessError) as error:
        return {**result, "status": "unavailable", "reason": type(error).__name__}
    # Go can exit zero when the requested test did not execute.
    exercised = "--- PASS: TestWeyraCodeStatsSmoke " in run.stdout
    return {
        **result, "status": "passed" if run.returncode == 0 and exercised else "failed",
        "output": (run.stdout + run.stderr)[-4000:],
    }


# ---------------------------------------------------------------------------
# 2. SkillLearnBench pinned engineering pilot split & native Docker adapter
# ---------------------------------------------------------------------------

# Pre-fixed Weyra engineering pilot split (NOT an official SkillLearnBench split):
# 2 development, 2 protected (validation), 2 affected (validation), 5 holdout test = 11 instances.
SKILLLEARNBENCH_PILOT_SPLIT: dict[str, list[dict[str, str]]] = {
    "github-repo-analytics": [
        {"instance": "instance-1", "split": "development", "role": "affected"},
        {"instance": "instance-2", "split": "validation", "role": "protected"},
        {"instance": "instance-3", "split": "validation", "role": "affected"},
        {"instance": "instance-4", "split": "test", "role": "holdout"},
        {"instance": "instance-5", "split": "test", "role": "holdout"},
    ],
    "offer-letter-generator": [
        {"instance": "instance-1", "split": "development", "role": "affected"},
        {"instance": "instance-2", "split": "validation", "role": "protected"},
        {"instance": "instance-3", "split": "validation", "role": "affected"},
        {"instance": "instance-4", "split": "test", "role": "holdout"},
        {"instance": "instance-5", "split": "test", "role": "holdout"},
        {"instance": "instance-6", "split": "test", "role": "holdout"},
    ],
}


def validate_pilot_split(split_spec: dict[str, list[dict[str, str]]] = SKILLLEARNBENCH_PILOT_SPLIT) -> dict[str, Any]:
    """Verify fixed pilot split counts and guarantee zero overlap across splits."""
    counts = {"development": 0, "validation_protected": 0, "validation_affected": 0, "test": 0}
    seen: set[tuple[str, str]] = set()
    for family, entries in split_spec.items():
        for entry in entries:
            key = (family, entry["instance"])
            if key in seen:
                raise ValueError(f"Split leakage: duplicate instance {key}")
            seen.add(key)
            split = entry["split"]
            role = entry["role"]
            if split == "development":
                counts["development"] += 1
            elif split == "validation" and role == "protected":
                counts["validation_protected"] += 1
            elif split == "validation" and role == "affected":
                counts["validation_affected"] += 1
            elif split == "test":
                counts["test"] += 1
            else:
                raise ValueError(f"Unexpected split/role combination: {entry}")
    return {
        "total_instances": len(seen),
        "counts": counts,
        "split_type": "weyra_prefixed_engineering_pilot",
        "upstream_commit": SKILLLEARNBENCH_PINNED_COMMIT,
    }


class SkillLearnBenchAdapter:
    """Run registered Weyra trials through SkillLearnBench's pinned Docker runner."""

    def __init__(self, repo_path: Path | str | None = None):
        self.repo_path = Path(repo_path).resolve() if repo_path else None

    def preflight(self) -> dict[str, Any]:
        """Inspect Docker daemon, pinned upstream checkout, and task verifier paths."""
        docker_bin = shutil.which("docker")
        docker_ok = False
        docker_error = ""
        if docker_bin:
            try:
                proc = subprocess.run(
                    [docker_bin, "info"], capture_output=True, text=True, timeout=10
                )
                docker_ok = proc.returncode == 0
                if not docker_ok:
                    docker_error = (proc.stderr or proc.stdout).strip()[:240]
            except (OSError, subprocess.SubprocessError) as exc:
                docker_error = type(exc).__name__
        else:
            docker_error = "docker_binary_not_found"

        repo_ok = False
        repo_commit = None
        repo_error = ""
        if self.repo_path is None:
            repo_error = "skilllearnbench_repo_path_not_configured"
        elif not self.repo_path.is_dir():
            repo_error = "skilllearnbench_repo_not_found"
        else:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(self.repo_path), "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=10,
                )
                if proc.returncode == 0:
                    repo_commit = proc.stdout.strip()
                    repo_ok = repo_commit == SKILLLEARNBENCH_PINNED_COMMIT
                    if not repo_ok:
                        repo_error = f"commit_mismatch:{repo_commit}"
                    else:
                        dirty = subprocess.run(
                            ["git", "status", "--porcelain"], cwd=self.repo_path,
                            capture_output=True, text=True, check=True, timeout=10,
                        ).stdout.strip()
                        if dirty:
                            repo_ok, repo_error = False, "requires_clean_pinned_checkout"
                else:
                    repo_error = "not_a_git_checkout"
            except (OSError, subprocess.SubprocessError) as exc:
                repo_error = type(exc).__name__

        return {
            "ready": docker_ok and repo_ok,
            "docker_available": docker_ok,
            "docker_error": docker_error,
            "repo_available": repo_ok,
            "repo_commit": repo_commit,
            "expected_commit": SKILLLEARNBENCH_PINNED_COMMIT,
            "repo_error": repo_error,
            "pilot_split": validate_pilot_split(),
        }

    def run_pilot_trial(
        self, family: str, instance: str, *, model: str, wheel: Path,
        trials_dir: Path, skill_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Run one pilot instance and return the upstream result without interpreting reward."""
        case = next(
            (row for row in SKILLLEARNBENCH_PILOT_SPLIT.get(family, []) if row["instance"] == instance),
            None,
        )
        if case is None:
            raise ValueError("Unknown SkillLearnBench pilot instance")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
            raise ValueError("Invalid OpenAI model name")
        if not wheel.is_file() or not re.fullmatch(r"weyra-[A-Za-z0-9_.-]+\.whl", wheel.name):
            raise ValueError("Expected a built Weyra wheel")
        if skill_dir is not None and not skill_dir.is_dir():
            raise ValueError("Skill snapshot must be a directory")
        readiness = self.preflight()
        if not readiness["ready"]:
            return {"status": "unavailable", "reason": "benchmark_preflight_failed", "preflight": readiness}
        task = f"{family}/{family}-{instance.removeprefix('instance-')}"
        task_path = self.repo_path / "tasks" / task
        if not (task_path / "tests" / "test.sh").is_file() or not (task_path / "environment" / "Dockerfile").is_file():
            return {"status": "unavailable", "reason": "missing_upstream_task_files", "task": task}
        required = ["OPENAI_API_KEY"] + (["GH_TOKEN"] if family == "github-repo-analytics" else [])
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            return {"status": "unavailable", "reason": "missing_environment", "missing": missing}
        runner = Path(__file__).with_name("skilllearnbench_runner.py")
        cmd = [
            sys.executable, str(runner), str(self.repo_path), task, model,
            str(wheel.resolve()), str(trials_dir.resolve()),
        ]
        if skill_dir is not None:
            cmd.append(str(skill_dir.resolve()))
        run = subprocess.run(cmd, text=True, capture_output=True)
        try:
            result = json.loads(run.stdout)
        except ValueError:
            return {
                "status": "error", "reason": "upstream_runner_failed", "returncode": run.returncode,
                "diagnostic": run.stderr[-2000:],
            }
        status = "executed" if result.get("verifier_exit") == 0 and not result.get("error") else "error"
        return {"status": status, "task": task, "split": case["split"], "upstream_result": result}


# ---------------------------------------------------------------------------
# 3. Paired evaluation metrics (Section 19 — raw num/den, N/A on zero den)
# ---------------------------------------------------------------------------

def _ratio(num: int, den: int) -> dict[str, Any]:
    return {
        "numerator": num,
        "denominator": den,
        "value": None if den == 0 else round(num / den, 6),
        "display": "N/A" if den == 0 else f"{num}/{den} ({num / den:.1%})",
    }


def compute_paired_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Section 19 metrics with raw numerators/denominators and N/A on zero denominator."""
    affected_failed_old = 0
    affected_repaired = 0
    protected_passed_old = 0
    protected_retained = 0
    false_promotions = 0
    valid_promotions = 0
    relevant_val_cases = 0
    total_val_cases = 0
    holdout_passed = 0
    holdout_total = 0
    deferred_count = 0
    total_tokens = 0

    for rec in records:
        affected_failed_old += int(rec.get("affected_failed_old", 0))
        affected_repaired += int(rec.get("affected_repaired", 0))
        protected_passed_old += int(rec.get("protected_passed_old", 0))
        protected_retained += int(rec.get("protected_retained", 0))
        promoted = rec.get("status") == "updated"
        should_promote = bool(rec.get("should_promote", False))
        if promoted and not should_promote:
            false_promotions += 1
        elif promoted and should_promote:
            valid_promotions += 1
        if rec.get("status") == "deferred":
            deferred_count += 1
        relevant_val_cases += int(rec.get("relevant_validation_cases", 0))
        total_val_cases += int(rec.get("total_validation_cases", 0))
        holdout_passed += int(rec.get("retained_holdout_passed", 0))
        holdout_total += int(rec.get("retained_holdout_total", 0))
        total_tokens += int(rec.get("tokens", 0))

    return {
        "repair_rate": _ratio(affected_repaired, affected_failed_old),
        "retention_rate": _ratio(protected_retained, protected_passed_old),
        "false_promotion": false_promotions,
        "valid_promotion": valid_promotions,
        "validation_relevance": _ratio(relevant_val_cases, total_val_cases),
        "holdout_success_rate": _ratio(holdout_passed, holdout_total),
        "deferral_rate": _ratio(deferred_count, len(records)),
        "token_cost": total_tokens,
        "cost_per_promotion": (
            "N/A" if valid_promotions == 0 else round(total_tokens / valid_promotions, 2)
        ),
    }


# ---------------------------------------------------------------------------
# 4. Experiment 1: Zero-API Fixed-Candidate Paired Gate Comparison (Section 18)
# ---------------------------------------------------------------------------

async def run_paired_gate_experiment_offline() -> dict[str, Any]:
    """Run Section 18 Experiment 1 (Legacy Unscoped Gate vs Improved Scoped Gate) with 0 paid API calls."""

    def _make_runtime(responses: list[ModelResponse] | None = None) -> ModelRuntime:
        reg = ProviderRegistry()
        reg.register("offline", ScriptedProvider(list(responses or ())))
        rt = ModelRuntime(reg, {"main": ModelInfo("offline", "scripted", 64000, 1024)})
        rt.context_policy = {"headroom_tokens": 1024, "max_tokens": 1024, "retain_tokens": 256}
        return rt

    def _write_skill(root: Path, name: str, body: str) -> None:
        sdir = root / ".weyra" / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f'---\nname: "{name}"\nversion: "1.0.0"\ndescription: "Test skill"\nwhen_to_use: "Testing"\n---\n{body}\n',
            encoding="utf-8",
        )

    scenarios = [
        ("real_fix_no_regression", True),
        ("load_only_diff", False),
        ("fix_breaks_protected", False),
        ("no_matching_validation", False),
        ("tampered_report", False),
        ("no_gain_wording_edit", False),
    ]

    arm_records: dict[str, list[dict[str, Any]]] = {"legacy_gate": [], "scoped_gate": []}

    for scenario_name, should_promote in scenarios:
        for arm in ("legacy_gate", "scoped_gate"):
            with tempfile.TemporaryDirectory(prefix=f"weyra-exp1-{arm}-") as tmp:
                root = Path(tmp)
                _write_skill(root, "target-skill", "Baseline instructions.")
                skills = SkillStore(root, skill_dirs=[])
                store = EvolutionStore(skills)
                old = skills.load("target-skill")
                runtime = _make_runtime()
                budget = Budget()

                if arm == "legacy_gate":
                    # Legacy unscoped manifest shared across skills (no skill_id/role/split).
                    manifest = {
                        "cases": [
                            {
                                "id": "case-affected",
                                "prompt": "Fix affected task",
                                "files": {},
                                "expected_artifacts": {"out.txt": "ok"},
                            },
                            {
                                "id": "case-protected",
                                "prompt": "Preserve protected task",
                                "files": {},
                                "expected_artifacts": {"keep.txt": "ok"},
                            },
                        ]
                    }
                else:
                    if scenario_name == "no_matching_validation":
                        manifest = {
                            "cases": [
                                {
                                    "id": "other-case",
                                    "skill_id": "other-skill",
                                    "role": "affected",
                                    "split": "validation",
                                    "prompt": "Other skill task",
                                    "files": {},
                                    "expected_artifacts": {"out.txt": "ok"},
                                }
                            ]
                        }
                    else:
                        manifest = {
                            "cases": [
                                {
                                    "id": "case-affected",
                                    "skill_id": "target-skill",
                                    "role": "affected",
                                    "split": "validation",
                                    "prompt": "Fix affected task",
                                    "files": {},
                                    "expected_artifacts": {"out.txt": "ok"},
                                },
                                {
                                    "id": "case-protected",
                                    "skill_id": "target-skill",
                                    "role": "protected",
                                    "split": "validation",
                                    "prompt": "Preserve protected task",
                                    "files": {},
                                    "expected_artifacts": {"keep.txt": "ok"},
                                },
                            ]
                        }

                gate = SkillValidationGate(runtime, budget, manifest)

                async def fake_execute(snapshot, case, context=None):
                    is_cand = snapshot != old
                    protected = case["id"] == "case-protected"
                    if scenario_name in {"real_fix_no_regression", "tampered_report"}:
                        passed = protected or is_cand
                    elif scenario_name == "load_only_diff":
                        passed = True
                    elif scenario_name == "fix_breaks_protected":
                        passed = is_cand != protected
                    elif scenario_name == "no_matching_validation":
                        passed = is_cand
                    else:
                        passed = protected
                    loaded = is_cand or scenario_name != "load_only_diff"
                    if arm == "legacy_gate":
                        return {
                            "passed": passed and loaded, "hard_failures": int(not loaded),
                            "hard_checks": [{"name": "skill_loaded", "passed": loaded}],
                            "final": "", "artifacts": {},
                        }
                    return {
                        "passed": passed, "hard_failures": 0, "final": "",
                        "artifacts": {path: content if passed else None
                                      for path, content in case["expected_artifacts"].items()},
                        "hard_checks": [
                            {"name": name, "passed": True}
                            for name in ("preserve_inputs", "no_extra_outputs", "complete_run", "skill_bundle_unchanged")
                        ],
                        "correctness_checks": [
                            {"name": name, "passed": passed}
                            for name in ("required_outputs", "expected_exact_artifacts", "expected_artifacts")
                        ],
                        "execution_status": "completed", "attribution_valid": loaded,
                        "attribution": {
                            "valid": loaded, "expected_hash": snapshot.content_hash,
                            "loaded_hash": snapshot.content_hash if loaded else None,
                        },
                    }

                gate._execute_case = fake_execute

                if scenario_name == "tampered_report":
                    orig_eval = gate.evaluate

                    async def tampered_eval(*args, **kwargs):
                        rep = await orig_eval(*args, **kwargs)
                        if rep.get("per_case"):
                            rep["per_case"].pop()
                        return rep

                    gate.evaluate = tampered_eval

                proposal_calls = 0

                async def propose(_):
                    nonlocal proposal_calls
                    proposal_calls += 1
                    return {
                        "action": "apply",
                        "name": "target-skill",
                        "edits": [{"op": "append", "content": f"Candidate for {scenario_name}."}],
                    }

                try:
                    res = await store.maintain(
                        {"skill_id": "target-skill"},
                        propose,
                        permission_mode="acceptEdits",
                        validation_gate=gate,
                    )
                finally:
                    await runtime.close()

                retained = skills.load("target-skill")
                promoted = res["status"] == "updated"
                arm_records[arm].append({
                    "scenario": scenario_name,
                    "should_promote": should_promote,
                    "status": res["status"],
                    "reason": res.get("reason", ""),
                    "retained_version": retained.version,
                    "proposal_calls": proposal_calls,
                    "affected_failed_old": 1 if scenario_name in {"real_fix_no_regression", "fix_breaks_protected", "no_gain_wording_edit"} else 0,
                    "affected_repaired": 1 if (scenario_name == "real_fix_no_regression" and promoted) else 0,
                    "protected_passed_old": 1 if scenario_name in {"real_fix_no_regression", "fix_breaks_protected", "load_only_diff", "no_gain_wording_edit"} else 0,
                    "protected_retained": 0 if (scenario_name == "fix_breaks_protected" and promoted) else (1 if scenario_name in {"real_fix_no_regression", "fix_breaks_protected", "load_only_diff", "no_gain_wording_edit"} else 0),
                    "relevant_validation_cases": 0 if (scenario_name == "no_matching_validation" and arm == "legacy_gate") else (0 if scenario_name == "no_matching_validation" else 2),
                    "total_validation_cases": 2 if (scenario_name == "no_matching_validation" and arm == "legacy_gate") else (0 if scenario_name == "no_matching_validation" else 2),
                    "tokens": budget.total_tokens,
                })

    return {
        "experiment": "experiment_1_fixed_candidate_gate_comparison",
        "mode": "zero_api_synthetic_fixtures",
        "public_holdout_executed": False,
        "legacy_gate": {
            "metrics": compute_paired_metrics(arm_records["legacy_gate"]),
            "scenarios": arm_records["legacy_gate"],
        },
        "scoped_gate": {
            "metrics": compute_paired_metrics(arm_records["scoped_gate"]),
            "scenarios": arm_records["scoped_gate"],
        },
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill-up-repo", type=Path)
    parser.add_argument("--skilllearnbench-repo", type=Path)
    parser.add_argument("--task-family", choices=SKILLLEARNBENCH_PILOT_SPLIT)
    parser.add_argument("--instance")
    parser.add_argument("--model")
    parser.add_argument("--weyra-wheel", type=Path)
    parser.add_argument("--trials-dir", type=Path)
    parser.add_argument("--skill-dir", type=Path)
    args = parser.parse_args()
    if any((args.task_family, args.instance, args.model, args.weyra_wheel, args.trials_dir, args.skill_dir)):
        if not all((args.task_family, args.instance, args.model, args.weyra_wheel,
                    args.trials_dir, args.skilllearnbench_repo)):
            parser.error("A pilot trial requires the pinned checkout, task family, instance, model, wheel and trials directory")
        try:
            result = SkillLearnBenchAdapter(args.skilllearnbench_repo).run_pilot_trial(
                args.task_family, args.instance, model=args.model, wheel=args.weyra_wheel,
                trials_dir=args.trials_dir, skill_dir=args.skill_dir,
            )
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(int(result["status"] != "executed"))
    smoke = run_skill_up_smoke(args.skill_up_repo)
    adapter = SkillLearnBenchAdapter(args.skilllearnbench_repo)
    preflight = adapter.preflight()
    exp1 = asyncio.run(run_paired_gate_experiment_offline())
    print(json.dumps({
        "skill_up_smoke": smoke,
        "skilllearnbench_preflight": preflight,
        "experiment_1": exp1,
    }, ensure_ascii=False, indent=2))
    sys.exit(int(args.skill_up_repo is not None and smoke["status"] != "passed"))
