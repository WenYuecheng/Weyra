"""Bounded user replay evidence capture, immutable validation windows, and reviewable drafts.

Restores Weyra's historical `ReplayCapture` and `ReplayWindow` from commit
`d5f5c865334ef99b4040476a142d62fa4cdd5847`, and selectively adapts credential
redaction (`redact`) and reviewable candidate-case drafts from
`alibaba/skill-up` (`plugins/codex-skill-up/scripts/observer.py`,
commit `4eac9f12eae1e8267d3c9e65a4ad24f97cc6806f`).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from weyra.frontmatter import atomic, file_lock, reject_symlinks

MAX_FILE_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 128 * 1024
MAX_FILES = 8
MAX_CONTEXT_CHARS = 8000

# Directory-wide search/listing or shell/MCP tools cannot be faithfully replayed
# from first-access file preimages alone; retain experience records without auto-replay.
REPLAY_TOOLS = frozenset({"skill", "read_file", "write_file", "edit_file"})

# Selective credential patterns adapted from alibaba/skill-up observer.py (4eac9f12)
# plus standard provider token formats.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("kv_secret", re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password|passwd)\s*[:=]\s*['\"]?[^\s'\",;]{6,}['\"]?")),
)


def _json(value) -> str:
    """Serialize deterministically with sorted keys and compact separators."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serialized data."""
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def contains_secret(text: str) -> bool:
    """Return True if text matches any known credential/secret pattern."""
    if not isinstance(text, str) or not text:
        return False
    return any(pattern.search(text) for _, pattern in _SECRET_PATTERNS)


def redact(text: str) -> tuple[str, bool]:
    """Redact matched credential patterns, returning (redacted_text, had_secret)."""
    if not isinstance(text, str) or not text:
        return "", False
    changed = False
    out = text
    for label, pattern in _SECRET_PATTERNS:
        replaced, count = pattern.subn(f"[REDACTED:{label}]", out)
        if count:
            changed = True
            out = replaced
    return out, changed


class ReplayCapture:
    """Capture first-access file preimages under the tool file lock (restored from d5f5c86)."""

    def __init__(self, turn_id: str, messages: list, *, system_instructions: str = ""):
        self.turn_id = turn_id
        self.files: dict[str, str | None] = {}
        self.written: list[str] = []
        self.reason = ""
        self.size = 0
        self.require_context(bool(system_instructions) or any(
            message.role in {"assistant", "tool"} or
            message.role == "user" and message.source not in {"skills", "project_rules", "current_date"}
            for message in messages
        ))

    def require_context(self, required: bool) -> None:
        """Keep turns that depend on context the validator does not reconstruct as review-only."""
        if required:
            self.reason = self.reason or "context_not_replayable"

    def tool(self, name: str) -> None:
        """Record a tool execution; mark non-replayable if outside REPLAY_TOOLS."""
        if name not in REPLAY_TOOLS:
            self.reason = self.reason or "unsupported_tool:" + name

    def file(self, relative: str, raw: bytes | None, *, write: bool = False) -> None:
        """Record first-access preimage bytes (or None if newly created), never overwriting."""
        path = PurePosixPath(relative)
        if ".weyra" in path.parts:
            return
        if path.is_absolute() or ".." in path.parts or path.name.startswith(".env"):
            self.reason = self.reason or "unsupported_input_path"
            return
        if relative not in self.files:
            if len(self.files) >= MAX_FILES or (
                raw is not None
                and (len(raw) > MAX_FILE_BYTES or self.size + len(raw) > MAX_SNAPSHOT_BYTES)
            ):
                self.reason = self.reason or "files_exceed_replay_limit"
                return
            if raw is not None and b"\x00" in raw:
                self.reason = self.reason or "non_text_input"
                return
            try:
                content = raw.decode("utf-8") if raw is not None else None
            except UnicodeError:
                self.reason = self.reason or "non_text_input"
                return
            if content is not None and contains_secret(content):
                self.reason = self.reason or "sensitive_input_detected"
                return
            self.files[relative] = content
            self.size += len(raw) if raw is not None else 0
        if write and relative not in self.written:
            self.written.append(relative)

    def snapshot(self) -> dict:
        """Produce a JSON-safe immutable replay snapshot dictionary."""
        return json.loads(
            _json({
                "turn_id": self.turn_id,
                "complete": not self.reason,
                "reason": self.reason,
                "files": self.files,
                "written_paths": self.written,
            })
        )


def replay_audit_window(window: dict) -> dict:
    """Keep replay metadata and redacted interaction text in shared audit records."""
    replay = window.get("replay")
    if not isinstance(replay, dict):
        return window
    return {
        **{
            key: redact(value)[0] if isinstance(value, str) and key in {"user", "assistant", "feedback"} else value
            for key, value in window.items() if key != "replay"
        },
        "replay": {
            "turn_id": replay.get("turn_id"),
            "complete": False,
            "reason": replay.get("reason") or "replay_payload_not_persisted",
            "snapshot_hash": _hash(replay) if "files" in replay else replay.get("snapshot_hash"),
        },
    }


@dataclass(frozen=True)
class ReplayWindow:
    """不可变回放评测窗口实体 (Immutable Replay Evaluation Window)。

    持有开发集与独立验证集样本用例，调用方仅获取用例深拷贝，绝不暴露内部可变状态。
    """

    version: str
    payload: str
    reason: str = ""

    @property
    def cases(self) -> list[dict]:
        """获取窗口包含的所有测试用例的新生独立列表。"""
        return json.loads(self.payload)

    @property
    def development(self) -> list[dict]:
        """获取开发集证据用例列表（仅用于探索优化，排除在晋升准入计算之外）。"""
        return [case for case in self.cases if case["split"] == "development"]

    @property
    def validation(self) -> list[dict]:
        """获取宿主精选的独立验证集用例列表（决定技能是否能正式发布）。"""
        return [case for case in self.cases if case["split"] == "validation"]


def build_replay_draft(project: Path | str, evidence: dict, *, skill_id: str) -> dict:
    """Build a redacted, pending-review regression draft from a turn's ReplayCapture and feedback.

    User feedback aids the reviewer but is NEVER promoted automatically into trusted assertions.
    """
    project_root = str(Path(project).resolve())
    snapshot = evidence.get("replay")
    raw_user = str(evidence.get("user", ""))
    raw_feedback = str(evidence.get("feedback", ""))
    redacted_user, user_secret = redact(raw_user)
    redacted_feedback, _ = redact(raw_feedback)
    turn_id = str(
        evidence.get("turn_id")
        or (snapshot.get("turn_id") if isinstance(snapshot, dict) else "")
        or "unknown"
    )

    reason = ""
    files: dict[str, str] = {}
    written: list[str] = []
    if not isinstance(snapshot, dict):
        reason = "missing_replay_snapshot"
    elif not snapshot.get("complete"):
        reason = str(snapshot.get("reason") or "incomplete_replay_snapshot")
    elif snapshot.get("context") or snapshot.get("system_instructions"):
        reason = "context_not_replayable"
    elif not redacted_user.strip() or len(redacted_user) > MAX_CONTEXT_CHARS:
        reason = "invalid_replay_prompt"
    elif user_secret:
        reason = "sensitive_input_detected"
    else:
        raw_files = snapshot.get("files", {})
        if not isinstance(raw_files, dict):
            reason = "invalid_replay_files"
        else:
            for rel, content in raw_files.items():
                if content is None:
                    continue
                if not isinstance(content, str) or contains_secret(content):
                    reason = "sensitive_input_detected"
                    files = {}
                    break
                files[rel] = content
            if not reason:
                written = [p for p in snapshot.get("written_paths", ()) if isinstance(p, str)]

    replayable = not reason
    input_fingerprint = _hash({
        "prompt": redacted_user.strip(),
        "files": files if replayable else {},
        "written_paths": written if replayable else [],
    })
    draft_id = "replay-" + _hash({
        "project": project_root,
        "source_turn_id": turn_id,
        "skill_id": skill_id,
        "input_fingerprint": input_fingerprint,
    })[:16]

    existing_inputs = set(files)
    written_set = set(written)
    return {
        "id": draft_id,
        "skill_id": skill_id,
        "source_turn_id": turn_id,
        "input_fingerprint": input_fingerprint,
        "replayable": replayable,
        "reason": reason,
        "feedback_summary": redacted_feedback[:1000],
        "review": {"status": "pending"},
        "case": {
            "id": draft_id,
            "skill_id": skill_id,
            "role": "affected",
            "split": "development",
            "source": "replay",
            "source_turn_id": turn_id,
            "input_fingerprint": input_fingerprint,
            "prompt": redacted_user,
            "files": files if replayable else {},
            "rubric": "",
            "output_mode": "files" if written else "text",
            "expected_artifacts": {},
            "hard_constraints": {
                "protected_input_paths": sorted(existing_inputs - written_set),
                "writable_input_paths": sorted(existing_inputs & written_set),
                "required_output_paths": list(written),
                "allowed_output_paths": list(written),
            },
        },
    }


class ReplayDraftStore:
    """Private store for redacted, maintainer-reviewed replay regression drafts."""

    def __init__(self, root: Path):
        self.root = Path(root)
        reject_symlinks(self.root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, draft_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", draft_id):
            raise ValueError("Invalid replay draft ID")
        path = self.root / f"{draft_id}.json"
        reject_symlinks(path)
        return path

    def save(self, draft: dict) -> tuple[Path, bool]:
        """Persist a draft idempotently; returns (path, created_new)."""
        path = self._path(str(draft["id"]))
        with file_lock(self.root / ".drafts.lock"):
            if path.exists():
                return path, False
            atomic(path, json.dumps(draft, ensure_ascii=False, indent=2, sort_keys=True))
            return path, True

    def get(self, draft_id: str) -> dict:
        path = self._path(draft_id)
        return json.loads(path.read_text(encoding="utf-8"))

    def list(self, *, skill_id: str | None = None, status: str | None = None) -> list[dict]:
        items: list[dict] = []
        for path in sorted(self.root.glob("*.json")):
            reject_symlinks(path)
            try:
                draft = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if skill_id is not None and draft.get("skill_id") != skill_id:
                continue
            if status is not None and (draft.get("review") or {}).get("status") != status:
                continue
            items.append(draft)
        return items

    def approve(
        self,
        draft_id: str,
        manifest_path: Path | str,
        *,
        split: str = "development",
        role: str = "affected",
        expected_artifacts: dict[str, str] | None = None,
        expected_semantic_artifacts: dict | None = None,
        rubric: str | None = None,
        criteria: list[str] | None = None,
        deterministic_only: bool | None = None,
    ) -> dict:
        """Approve a replay draft with explicit verified assertions and register it idempotently."""
        from weyra.skill_judge import _manifest_case_key, _manifest_cases

        if split != "development":
            raise ValueError("Approved replay draft split must be development")
        if role not in {"affected", "protected"}:
            raise ValueError("Approved replay draft role must be affected or protected")
        mpath = Path(manifest_path)
        reject_symlinks(mpath)
        draft_path = self._path(draft_id)
        with file_lock(self.root / ".drafts.lock"), file_lock(mpath.parent / ".manifest.lock"):
            draft = json.loads(draft_path.read_text(encoding="utf-8"))
            if not draft.get("replayable"):
                raise ValueError(
                    f"Replay draft {draft_id} is not replayable: {draft.get('reason') or 'incomplete'}"
                )
            case = json.loads(_json(draft["case"]))
            case["split"] = split
            case["role"] = role
            if expected_artifacts is not None:
                case["expected_artifacts"] = dict(expected_artifacts)
            if expected_semantic_artifacts is not None:
                case.setdefault("hard_constraints", {})["expected_semantic_artifacts"] = dict(
                    expected_semantic_artifacts
                )
            if rubric is not None:
                case["rubric"] = rubric
            if criteria is not None:
                case["criteria"] = list(criteria)
            if deterministic_only is not None:
                case["deterministic_only"] = deterministic_only
            if (
                not case.get("expected_artifacts")
                and not (case.get("hard_constraints") or {}).get("expected_semantic_artifacts")
                and not str(case.get("rubric", "")).strip()
                and not case.get("criteria")
            ):
                raise ValueError("Approving a replay draft requires explicit verified acceptance criteria")

            # Validate the candidate case against strict scoped manifest rules before writing.
            _manifest_cases({"cases": [case]}, require_scoped=True)

            if mpath.exists():
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
            else:
                manifest = {"cases": []}
            case_key = _manifest_case_key(manifest)
            _manifest_cases(manifest, require_scoped=True)
            cases = manifest[case_key]
            registered = next((
                existing for existing in cases
                if existing.get("id") == case["id"] or (
                    existing.get("skill_id") == case["skill_id"]
                    and existing.get("split") == case["split"]
                    and existing.get("input_fingerprint") == case.get("input_fingerprint")
                    and case.get("input_fingerprint")
                )
            ), None)
            if registered is None:
                cases.append(case)
                _manifest_cases(manifest, require_scoped=True)
                atomic(mpath, json.dumps(manifest, ensure_ascii=False, indent=2))
            else:
                identity_fields = {"id", "source_turn_id"}
                if {k: v for k, v in registered.items() if k not in identity_fields} != {
                    k: v for k, v in case.items() if k not in identity_fields
                }:
                    raise ValueError("Registered replay case differs from the approved assertions")
                case = registered
            draft["review"] = {
                "status": "approved",
                "registered_split": split,
                "registered_role": role,
            }
            draft["case"] = case
            atomic(draft_path, json.dumps(draft, ensure_ascii=False, indent=2, sort_keys=True))
            return {"status": "duplicate" if registered is not None else "registered", "case": case, "draft": draft}
