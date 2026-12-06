"""Register Weyra in a fresh process and delegate one trial to upstream SkillLearnBench."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
import json
from pathlib import Path
import shutil
import sqlite3
import sys


def collect_weyra_telemetry(project_dir: Path | str, output_path: Path | str | None = None) -> dict:
    """Read the latest Weyra SQLite session in read-only mode and extract skill & ledger telemetry."""
    from weyra.trace_audit import audit_records

    project = Path(project_dir).resolve()
    db_path = project / ".weyra" / "state.db"
    out = {
        "session_found": False,
        "session_id": None,
        "activated_skills": [],
        "exposed_skills": [],
        "turn_state": "unknown",
        "usage": {
            "known": False,
            "total_tokens": None,
            "accounted_tokens": None,
            "calls": 0,
            "unknown_calls": 0,
            "cost_known": False,
            "cost_cny": None,
        },
    }
    if db_path.is_file():
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT session_id FROM sessions ORDER BY updated DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if row:
                session_id = row[0]
                rows = db.execute(
                    "SELECT id, parent, kind, data FROM events WHERE session_id=? ORDER BY seq",
                    (session_id,),
                ).fetchall()
                records = [
                    {"id": rid, "parent": parent, "kind": kind, "data": json.loads(raw)}
                    for rid, parent, kind, raw in rows
                ]
                rep = audit_records(records, session_id=session_id)
                turn_ends = [
                    r["data"]
                    for r in records
                    if r.get("kind") == "turn_end" and isinstance(r.get("data"), dict)
                ]
                settlements = [
                    r["data"]
                    for r in records
                    if r.get("kind") == "budget_settlement" and isinstance(r.get("data"), dict)
                ]
                checkpoints = [
                    r["data"]
                    for r in records
                    if r.get("kind") == "budget_checkpoint" and isinstance(r.get("data"), dict)
                ]
                latest_cp = checkpoints[-1] if checkpoints else {}
                pending_calls = len(latest_cp.get("pending") or {})
                unknown_calls = sum(1 for item in settlements if item.get("tokens") is None) + pending_calls
                calls = max(len(settlements), int(latest_cp.get("calls", 0) or 0))
                known = bool(settlements) and unknown_calls == 0
                total_tokens = (
                    sum(int(item["tokens"]) for item in settlements if item.get("tokens") is not None)
                    if known
                    else None
                )
                accounted_tokens = (
                    sum(int(item.get("accounted_tokens", 0) or 0) for item in settlements)
                    if settlements
                    else None
                )
                cost_known = (
                    bool(settlements)
                    and pending_calls == 0
                    and all(item.get("cost_known") is True for item in settlements)
                )
                cost_cny = (
                    str(latest_cp.get("total_cost_cny"))
                    if cost_known and latest_cp.get("total_cost_cny") is not None
                    else None
                )
                out["session_found"] = True
                out["session_id"] = session_id
                out["activated_skills"] = list(rep.skill_funnel.activated)
                out["exposed_skills"] = list(rep.skill_funnel.exposed)
                if turn_ends and isinstance(turn_ends[-1].get("state"), str):
                    out["turn_state"] = turn_ends[-1]["state"]
                else:
                    out["turn_state"] = "completed" if rep.process.completed else "incomplete"
                out["usage"] = {
                    "known": known,
                    "total_tokens": total_tokens,
                    "accounted_tokens": accounted_tokens,
                    "calls": calls,
                    "unknown_calls": unknown_calls,
                    "cost_known": cost_known,
                    "cost_cny": cost_cny,
                }
    if output_path is not None:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def main() -> int:
    """Delegate one trial to upstream SkillLearnBench, or collect telemetry inside the container."""
    if len(sys.argv) >= 2 and sys.argv[1] == "--collect-telemetry":
        proj = sys.argv[2] if len(sys.argv) > 2 else "."
        dest = sys.argv[3] if len(sys.argv) > 3 else "/logs/agent/weyra-telemetry.json"
        collect_weyra_telemetry(proj, dest)
        return 0

    checkout, task, model, wheel, trials_dir, *skills = sys.argv[1:]
    sys.path.insert(0, checkout)
    from agents import AGENTS
    from core.eval_runner import _mk_trial_name, _trial_path, run_task

    wheel_path = Path(wheel)
    skill_dir = Path(skills[0]) if skills else None
    skill_config = "weyra_snapshot" if skill_dir else "no_skill"
    _, trial_id = _mk_trial_name(task, skill_config)
    trial = _trial_path(task, skill_config, trial_id, trials_dir=Path(trials_dir))
    install_dir = trial / "agent"
    install_dir.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(wheel_path, install_dir / wheel_path.name)
    shutil.copyfile(Path(__file__).resolve(), install_dir / "collect_weyra_telemetry.py")
    AGENTS["weyra"] = {
        "name": "Weyra",
        "env": ["OPENAI_API_KEY"],
        "install": (
            "python3 -m pip install --break-system-packages --target /tmp/weyra-package "
            f"/logs/agent/{wheel_path.name}"
        ),
        "run": (
            'PYTHONPATH=/tmp/weyra-package python3 -m weyra --project "$(pwd)" '
            "--provider openai --model {model} --max-steps {max_steps} "
            '--permission-mode bypassPermissions --no-memory --no-evolution -- "$(cat {instruction_file})"; '
            "rc=$?; "
            'PYTHONPATH=/tmp/weyra-package python3 /logs/agent/collect_weyra_telemetry.py '
            '--collect-telemetry "$(pwd)" /logs/agent/weyra-telemetry.json || true; '
            "exit $rc"
        ),
    }
    with redirect_stdout(sys.stderr):
        _, result = run_task(
            task, agent_id="weyra", model=model, skill_config=skill_config,
            skill_source_dir=skill_dir, trial_id=trial_id, trials_dir=Path(trials_dir),
        )
    telemetry_path = install_dir / "weyra-telemetry.json"
    telemetry = None
    if telemetry_path.is_file():
        try:
            telemetry = json.loads(telemetry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            telemetry = None
    try:
        native_reward = (trial / "verifier" / "reward.txt").read_text(encoding="utf-8").strip()
        reward_valid = native_reward in {"0", "1"} and int(native_reward) == result.get("reward")
    except (OSError, UnicodeError):
        reward_valid = False
    print(json.dumps({
        "upstream_result": result,
        "weyra_telemetry": telemetry,
        "reward_verified": reward_valid,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
