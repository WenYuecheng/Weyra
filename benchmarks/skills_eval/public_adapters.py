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
import hashlib
from importlib.util import find_spec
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
from weyra.frontmatter import atomic, reject_symlinks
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


def classify_pilot_trial_outcome(
    upstream_result: dict[str, Any] | None,
    telemetry: dict[str, Any] | None,
    *,
    timed_out: bool = False,
    reward_file_exists: bool | None = None,
) -> dict[str, Any]:
    """Classify one real SkillLearnBench trial without fabricating missing verdicts or usage."""
    usage_raw = (telemetry or {}).get("usage") if isinstance(telemetry, dict) else None
    total_tokens = usage_raw.get("total_tokens") if isinstance(usage_raw, dict) else None
    usage_known = (
        isinstance(usage_raw, dict) and usage_raw.get("known") is True
        and type(total_tokens) is int and total_tokens >= 0
    )
    token_usage = (
        {
            "known": True,
            "total_tokens": total_tokens,
            "accounted_tokens": usage_raw.get("accounted_tokens"),
            "calls": int(usage_raw.get("calls", 0)),
            "unknown_calls": int(usage_raw.get("unknown_calls", 0)),
            "cost_known": bool(usage_raw.get("cost_known", False)),
            "cost_cny": usage_raw.get("cost_cny"),
        }
        if usage_known
        else {
            "known": False,
            "total_tokens": "unknown",
            "accounted_tokens": usage_raw.get("accounted_tokens") if isinstance(usage_raw, dict) else None,
            "calls": int((usage_raw or {}).get("calls", 0)) if isinstance(usage_raw, dict) else 0,
            "unknown_calls": int((usage_raw or {}).get("unknown_calls", 0)) if isinstance(usage_raw, dict) else 0,
            "cost_known": False,
            "cost_cny": "unknown",
        }
    )
    skill_loading = (
        {
            "known": True,
            "activated_skills": list(telemetry.get("activated_skills", ())),
            "turn_state": telemetry.get("turn_state", "unknown"),
        }
        if isinstance(telemetry, dict) and telemetry.get("session_found") is not False
        else {"known": False, "activated_skills": [], "turn_state": "unknown"}
    )
    is_timeout = (
        timed_out
        or (
            isinstance(upstream_result, dict)
            and (
                upstream_result.get("agent_timed_out") is True
                or upstream_result.get("timeout") is True
                or upstream_result.get("verifier_exit") == -1
            )
        )
    )
    if is_timeout:
        return {
            "status": "timeout",
            "agent_timed_out": bool(
                timed_out or (isinstance(upstream_result, dict) and upstream_result.get("agent_timed_out"))
            ),
            "verifier_timed_out": bool(
                isinstance(upstream_result, dict) and upstream_result.get("verifier_exit") == -1
            ),
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    if not isinstance(upstream_result, dict):
        return {
            "status": "execution_error",
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    if upstream_result.get("error"):
        return {
            "status": "execution_error",
            "error": str(upstream_result["error"]),
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    if "agent_exit" in upstream_result and upstream_result.get("agent_exit") != 0:
        return {
            "status": "execution_error",
            "agent_exit": upstream_result.get("agent_exit"),
            "error": f"agent_exit:{upstream_result.get('agent_exit')}",
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    reward = upstream_result.get("reward")
    verifier_exit = upstream_result.get("verifier_exit")
    if reward_file_exists is False or verifier_exit is None or type(reward) not in (int, float) or reward not in (0, 1):
        return {
            "status": "missing_verdict",
            "verifier_exit": verifier_exit,
            "reward": reward,
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    if verifier_exit != 0:
        return {
            "status": "execution_error",
            "error": f"verifier_exit:{verifier_exit}",
            "verifier_exit": verifier_exit,
            "reward": reward,
            "passed": None,
            "skill_loading": skill_loading,
            "token_usage": token_usage,
        }
    return {
        "status": "executed",
        "verifier_exit": verifier_exit,
        "reward": int(reward),
        "passed": reward == 1,
        "skill_loading": skill_loading,
        "token_usage": token_usage,
    }


def summarize_e2e_paired_trials(trials: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize real public-benchmark trials, keeping unknown usage and failures explicit."""
    valid = [t for t in trials if t.get("status") == "executed"]
    passed = sum(1 for t in valid if t.get("passed") is True)
    failed = sum(1 for t in valid if t.get("passed") is False)
    timeouts = sum(1 for t in trials if t.get("status") == "timeout")
    exec_errors = sum(1 for t in trials if t.get("status") == "execution_error")
    missing_verdict = sum(1 for t in trials if t.get("status") == "missing_verdict")
    deferred = sum(1 for t in trials if t.get("status") in {"deferred", "unavailable"})
    rejected = sum(1 for t in trials if t.get("status") == "rejected")
    known_tokens = sum(
        int(t["token_usage"]["total_tokens"])
        for t in trials
        if isinstance(t.get("token_usage"), dict) and t["token_usage"].get("known") is True
    )
    unknown_token_trials = sum(
        1 for t in trials
        if not (isinstance(t.get("token_usage"), dict) and t["token_usage"].get("known") is True)
    )
    return {
        "total_trials": len(trials),
        "valid_trials": len(valid),
        "passed": passed,
        "failed": failed,
        "rejected": rejected,
        "deferred": deferred,
        "timeout": timeouts,
        "execution_error": exec_errors,
        "missing_verdict": missing_verdict,
        "pass_rate": _ratio(passed, len(valid)),
        "known_tokens": known_tokens,
        "unknown_token_trials": unknown_token_trials,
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

        host_dependencies = [] if find_spec("json_repair") is not None else ["json-repair"]
        return {
            "ready": docker_ok and repo_ok and not host_dependencies,
            "docker_available": docker_ok,
            "docker_error": docker_error,
            "repo_available": repo_ok,
            "repo_commit": repo_commit,
            "expected_commit": SKILLLEARNBENCH_PINNED_COMMIT,
            "repo_error": repo_error,
            "missing_host_dependencies": host_dependencies,
            "pilot_split": validate_pilot_split(),
        }

    def run_pilot_trial(
        self, family: str, instance: str, *, model: str, wheel: Path,
        trials_dir: Path, skill_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Run one pilot instance through the native verifier."""
        case = next(
            (row for row in SKILLLEARNBENCH_PILOT_SPLIT.get(family, []) if row["instance"] == instance),
            None,
        )
        if case is None:
            raise ValueError("Unknown SkillLearnBench pilot instance")
        self._validate_trial_inputs(model, wheel)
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
        try:
            # Leave room for the upstream runner's separate 1800 s agent and verifier timeouts.
            run = subprocess.run(cmd, text=True, capture_output=True, timeout=5400)
        except subprocess.TimeoutExpired:
            outcome = classify_pilot_trial_outcome(None, None, timed_out=True)
            return {**outcome, "task": task, "split": case["split"]}
        try:
            payload = json.loads(run.stdout)
            if run.returncode or not isinstance(payload, dict) or "upstream_result" not in payload:
                raise ValueError("Invalid runner response")
        except ValueError:
            return {
                "status": "execution_error", "reason": "upstream_runner_failed", "returncode": run.returncode,
                "diagnostic": run.stderr[-2000:], "task": task, "split": case["split"],
            }
        upstream = payload["upstream_result"]
        telemetry = payload.get("weyra_telemetry")
        outcome = classify_pilot_trial_outcome(
            upstream, telemetry, reward_file_exists=payload.get("reward_verified") is True
        )
        return {
            **outcome,
            "task": task,
            "split": case["split"],
            "upstream_result": upstream,
            "weyra_telemetry": telemetry,
        }

    def run_paired_holdout(
        self, *, model: str, wheel: Path, trials_dir: Path,
        baseline_root: Path, candidate_root: Path,
    ) -> dict[str, Any]:
        """Run both frozen skill bundles on the same pinned holdout tasks."""
        holdout = [
            (family, case["instance"])
            for family, cases in SKILLLEARNBENCH_PILOT_SPLIT.items()
            for case in cases if case["split"] == "test"
        ]
        readiness = self.preflight()
        required = ("OPENAI_API_KEY", "GH_TOKEN")
        missing = [key for key in required if not os.environ.get(key)]
        if not readiness["ready"] or missing:
            return {
                "status": "unavailable", "planned_pairs": len(holdout), "valid_pairs": 0,
                "preflight": readiness, "missing_environment": missing,
            }
        self._validate_trial_inputs(model, wheel)
        roots = {"baseline": baseline_root, "candidate": candidate_root}
        snapshots = {}
        trials_dir = trials_dir.resolve()
        for arm, root in roots.items():
            for family in SKILLLEARNBENCH_PILOT_SPLIT:
                source = root / family
                reject_symlinks(source)
                if trials_dir.is_relative_to(source.resolve()):
                    raise ValueError("Paired trials directory must be outside the input skill bundles")
                # The upstream runner preserves resources when skills are direct child bundles.
                if not any(path.is_file() for path in source.glob("*/SKILL.md")):
                    raise ValueError(f"Expected a skill bundle under {source}")
                for item in source.rglob("*"):
                    reject_symlinks(item)
                snapshots[arm, family] = source
        trials_dir.mkdir(parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="paired-", dir=trials_dir)).resolve()
        wheel_copy = run_dir / wheel.name
        shutil.copyfile(wheel, wheel_copy)
        for (arm, family), source in snapshots.items():
            frozen = run_dir / "snapshots" / arm / family
            shutil.copytree(source, frozen)
            snapshots[arm, family] = frozen
        with wheel_copy.open("rb") as wheel_file:
            wheel_sha256 = hashlib.file_digest(wheel_file, "sha256").hexdigest()
        pairs = []
        for family, instance in holdout:
            pair = {
                arm: self.run_pilot_trial(
                    family, instance, model=model, wheel=wheel_copy,
                    trials_dir=run_dir / arm, skill_dir=snapshots[arm, family],
                )
                for arm in roots
            }
            pairs.append({"family": family, "instance": instance, **pair})
        valid = [
            pair for pair in pairs
            if all(pair[arm]["status"] == "executed" and type(pair[arm]["passed"]) is bool for arm in roots)
        ]
        with_tokens = [
            pair for pair in valid
            if all(pair[arm].get("token_usage", {}).get("known") is True for arm in roots)
        ]
        result = {
            "status": "executed" if len(valid) == len(pairs) else ("partial" if valid else "no_valid_pairs"),
            "upstream_commit": SKILLLEARNBENCH_PINNED_COMMIT,
            "model": model, "wheel_sha256": wheel_sha256, "run_dir": str(run_dir),
            "planned_pairs": len(holdout), "valid_pairs": len(valid),
            "paired_pass_rate": {
                arm: _ratio(sum(pair[arm]["passed"] for pair in valid), len(valid)) for arm in roots
            },
            "paired_token_usage": {
                "known_pairs": len(with_tokens),
                **{arm: sum(pair[arm]["token_usage"]["total_tokens"] for pair in with_tokens)
                   if with_tokens else None for arm in roots},
            },
            "arms": {arm: summarize_e2e_paired_trials([pair[arm] for pair in pairs]) for arm in roots},
            "pairs": pairs,
        }
        atomic(run_dir / "paired-result.json", json.dumps(result, ensure_ascii=False, indent=2))
        return result

    @staticmethod
    def _validate_trial_inputs(model: str, wheel: Path) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
            raise ValueError("Invalid OpenAI model name")
        if not wheel.is_file() or not re.fullmatch(r"weyra-[A-Za-z0-9_.-]+\.whl", wheel.name):
            raise ValueError("Expected a built Weyra wheel")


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
                    if arm == "legacy_gate":
                        # Historical read-only legacy gate evaluation (strict publication blocks unscoped gates).
                        proposal_calls += 1
                        candidate = store.apply(
                            "target-skill",
                            [{"op": "append", "content": f"Candidate for {scenario_name}."}],
                            base_hash=old.content_hash,
                            permission_mode="acceptEdits",
                            _prepare_only=True,
                        )
                        rep = await gate.evaluate(old, candidate)
                        if rep.get("approved"):
                            res = {"status": "updated", "reason": "approved"}
                        elif rep.get("deferred") or rep.get("execution_failed"):
                            res = {"status": "deferred", "reason": rep.get("reason", "")}
                        else:
                            res = {"status": "rejected", "reason": rep.get("reason", "")}
                    else:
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
                retained_version = "1.0.1" if (arm == "legacy_gate" and promoted) else retained.version
                arm_records[arm].append({
                    "scenario": scenario_name,
                    "should_promote": should_promote,
                    "status": res["status"],
                    "reason": res.get("reason", ""),
                    "retained_version": retained_version,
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
    parser.add_argument("--baseline-root", type=Path, help="Baseline skill bundles by family for paired holdout")
    parser.add_argument("--candidate-root", type=Path, help="Candidate skill bundles by family for paired holdout")
    args = parser.parse_args()
    if args.baseline_root or args.candidate_root:
        if not all((args.baseline_root, args.candidate_root, args.model, args.weyra_wheel,
                    args.trials_dir, args.skilllearnbench_repo)):
            parser.error("Paired holdout requires both roots, the pinned checkout, model, wheel and trials directory")
        if any((args.task_family, args.instance, args.skill_dir)):
            parser.error("The paired holdout uses its fixed task split and both skill roots")
        try:
            result = SkillLearnBenchAdapter(args.skilllearnbench_repo).run_paired_holdout(
                model=args.model, wheel=args.weyra_wheel, trials_dir=args.trials_dir,
                baseline_root=args.baseline_root, candidate_root=args.candidate_root,
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(int(result["status"] != "executed"))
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
