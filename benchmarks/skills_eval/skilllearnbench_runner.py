"""Register Weyra in a fresh process and delegate one trial to upstream SkillLearnBench."""

from contextlib import redirect_stdout
import json
from pathlib import Path
import shutil
import sys


def main() -> int:
    """Use upstream's trial layout, Docker execution, and native verifier unchanged."""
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
            '--permission-mode bypassPermissions --no-memory --no-evolution -- "$(cat {instruction_file})"'
        ),
    }
    with redirect_stdout(sys.stderr):
        _, result = run_task(
            task, agent_id="weyra", model=model, skill_config=skill_config,
            skill_source_dir=skill_dir, trial_id=trial_id, trials_dir=Path(trials_dir),
        )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
