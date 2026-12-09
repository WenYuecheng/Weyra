"""Bounded user replay evidence capture, immutable validation windows, and reviewable drafts.

Reuses Weyra's historical capture and window code from `d5f5c86` and
Alibaba skill-up's observation helpers via `weyra._skill_up_observer`.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys

from weyra import _skill_up_observer
from weyra.frontmatter import atomic, file_lock, reject_symlinks

MAX_FILE_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 128 * 1024
MAX_FILES = 8
MAX_CONTEXT_CHARS = 8000
MAX_RECONSTRUCTION_JSON_BYTES = 1_048_576
MAX_PENDING_DRAFTS_PER_SKILL = 10
MAX_PENDING_DRAFTS_PROJECT = 100
VALID_DRAFT_STATUSES = frozenset({"pending", "approved", "rejected", "archived"})

# Directory-wide search/listing or shell/MCP tools cannot be faithfully replayed
# from first-access file preimages alone; retain experience records without auto-replay.
REPLAY_TOOLS = frozenset({"skill", "read_file", "write_file", "edit_file"})

# Keep Weyra's additional patterns alongside the upstream observer's rules.
_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b")),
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
    return redact(text)[1]


def redact(text: str) -> tuple[str, bool]:
    """Redact matched credential patterns, returning (redacted_text, had_secret)."""
    if not isinstance(text, str) or not text:
        return "", False
    out, categories = _skill_up_observer.redact(text)
    changed = bool(categories)
    for label, pattern in _EXTRA_SECRET_PATTERNS:
        out, count = pattern.subn(f"[REDACTED:{label}]", out)
        changed = changed or bool(count)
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
    safe_window = {
        key: redact(value)[0] if isinstance(value, str) and key in {"user", "assistant", "feedback"} else value
        for key, value in window.items() if key != "replay"
    }
    replay = window.get("replay")
    if isinstance(replay, dict):
        safe_window["replay"] = {
            "turn_id": replay.get("turn_id"),
            "complete": False,
            "reason": redact(replay.get("reason"))[0] or "replay_payload_not_persisted",
            "snapshot_hash": _hash(replay) if "files" in replay else replay.get("snapshot_hash"),
        }
    return safe_window


@dataclass(frozen=True)
class ReplayWindow:
    """不可变回放评测窗口实体 (Immutable Replay Evaluation Window)。

    持有开发集与独立验证集样本用例，调用方仅获取用例深拷贝，绝不暴露内部可变状态。
    """

    version: str
    payload: str
    reason: str = ""
    excluded_validation_case_ids: tuple[str, ...] = ()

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


def build_replay_draft(
    project: Path | str, evidence: dict, *, skill_id: str, session_id: str | None = None,
    fallback_turn_id: str = "unknown",
) -> dict:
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
        or fallback_turn_id
    )

    reason = ""
    files: dict[str, str] = {}
    written: list[str] = []
    if not isinstance(snapshot, dict):
        reason = "missing_replay_snapshot"
    elif not snapshot.get("complete"):
        reason = redact(snapshot.get("reason"))[0] or "incomplete_replay_snapshot"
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
    feedback_summary = redacted_feedback[:1000]
    session_key = session_id or _hash(project_root)
    observation = {
        "host": {"name": "weyra"},
        "skill": {"name": skill_id},
        "attribution": {"method": "explicit" if evidence.get("skill_id") == skill_id else "resolved"},
        "input": {"text": redacted_user[:MAX_CONTEXT_CHARS]},
        "outcome": {
            "status": str((evidence.get("trace_summary") or {}).get("turn_state") or ""),
            "final_message": redact(evidence.get("assistant"))[0][:MAX_CONTEXT_CHARS],
        },
        "correlation": {"session_id": session_key, "turn_id": turn_id},
        "feedback": {"comment": feedback_summary},
    }
    observation["id"] = _skill_up_observer.assign_observation_id(observation)
    observation_case_id, description, draft_prompt = _skill_up_observer.candidate_case_fields(observation)
    input_fingerprint = _hash({
        "prompt": redacted_user.strip(),
        "files": files if replayable else {},
        "written_paths": written if replayable else [],
    })
    identity = {
        "project": project_root,
        "source_turn_id": turn_id,
        "skill_id": skill_id,
        "input_fingerprint": input_fingerprint,
    }
    if not replayable:
        # Incomplete captures of different sessions must never share a staged candidate.
        identity["session"] = session_key
        identity["feedback"] = feedback_summary
    draft_id = "replay-" + _hash(identity)[:16]

    existing_inputs = set(files)
    written_set = set(written)
    return {
        "id": draft_id,
        "skill_id": skill_id,
        "source_turn_id": turn_id,
        "input_fingerprint": input_fingerprint,
        "replayable": replayable,
        "reason": reason,
        "feedback_summary": feedback_summary,
        "observation_id": observation["id"],
        "observation_case_id": observation_case_id,
        "description": description,
        "review": {"status": "pending"},
        "case": {
            "id": draft_id,
            "skill_id": skill_id,
            "role": "affected",
            "split": "development",
            "source": "replay",
            "source_turn_id": turn_id,
            "input_fingerprint": input_fingerprint,
            "prompt": draft_prompt,
            "files": files if replayable else {},
            **({"replay_kind": "captured"} if replayable else {}),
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


def _reconstruction_inputs(reconstruction: dict) -> tuple[str, dict[str, str], list[str]]:
    if not isinstance(reconstruction, dict) or reconstruction.keys() - {
        "prompt", "files", "writable_input_paths",
    }:
        raise ValueError("Invalid reconstruction: expected prompt, files, and optional writable_input_paths")
    prompt = reconstruction.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_CONTEXT_CHARS:
        raise ValueError(f"Reconstruction needs a nonempty prompt of at most {MAX_CONTEXT_CHARS} characters")
    if "\x00" in prompt or contains_secret(prompt):
        raise ValueError("Reconstruction prompt contains binary data or credentials")
    files = reconstruction.get("files")
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError(f"Reconstruction needs an explicit files mapping of at most {MAX_FILES} files")
    total_size = 0
    for relative, content in files.items():
        if not isinstance(relative, str) or not relative or any(ch in relative for ch in "\x00\\:"):
            raise ValueError("Invalid reconstruction fixture path")
        path = PurePosixPath(relative)
        if (
            not path.parts or path.is_absolute() or path.as_posix() != relative
            or not {"..", ".weyra", ".git"}.isdisjoint(path.parts)
            or any(part.startswith(".env") for part in path.parts)
            or any(parent.as_posix() in files for parent in path.parents)
            or contains_secret(relative)
        ):
            raise ValueError("Invalid reconstruction fixture path")
        if not isinstance(content, str) or "\x00" in content or contains_secret(content):
            raise ValueError("Reconstruction fixtures require text without credentials")
        try:
            size = len(content.encode("utf-8"))
        except UnicodeError:
            raise ValueError("Reconstruction fixtures require UTF-8 text") from None
        total_size += size
        if size > MAX_FILE_BYTES or total_size > MAX_SNAPSHOT_BYTES:
            raise ValueError("Reconstruction fixtures exceed the replay input limits")
    writable = reconstruction.get("writable_input_paths", [])
    if not isinstance(writable, list) or any(not isinstance(p, str) or p not in files for p in writable):
        raise ValueError("Reconstruction writable_input_paths must name supplied fixture files")
    return prompt, dict(files), sorted(set(writable))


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

    def _pending_counts_unlocked(self, skill_id: str) -> tuple[int, int]:
        skill_pending = 0
        project_pending = 0
        for path in sorted(self.root.glob("*.json")):
            reject_symlinks(path)
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (item.get("review") or {}).get("status") == "pending":
                project_pending += 1
                if item.get("skill_id") == skill_id:
                    skill_pending += 1
        return skill_pending, project_pending

    def save_or_reuse(
        self, draft: dict, *, prepared_candidate: dict | None = None,
        before_attach: Callable[[dict], None] | None = None,
    ) -> tuple[Path, bool, dict]:
        """Persist a pending draft or reuse an identical pending draft, enforcing active limits."""
        path = self._path(str(draft["id"]))
        skill_id = str(draft.get("skill_id", ""))
        input_fp = str(draft.get("input_fingerprint", ""))
        feedback_summary = str(draft.get("feedback_summary", ""))

        def persist(destination: Path, record: dict) -> None:
            if prepared_candidate is not None:
                record["prepared_candidate"] = dict(prepared_candidate)
                if before_attach is not None:
                    before_attach(record)
            atomic(destination, json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True))

        with file_lock(self.root / ".drafts.lock"):
            # Reuse an existing PENDING draft with identical (skill_id, input_fingerprint, feedback_summary).
            # Historical APPROVED drafts NEVER auto-authorize new feedback.
            for existing_path in sorted(self.root.glob("*.json")):
                reject_symlinks(existing_path)
                try:
                    existing = json.loads(existing_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if (
                    (existing.get("review") or {}).get("status") == "pending"
                    and existing.get("skill_id") == skill_id
                    and existing.get("input_fingerprint") == input_fp
                    and existing.get("feedback_summary") == feedback_summary
                    and (
                        (draft.get("replayable") and existing.get("replayable"))
                        or existing.get("id") == draft.get("id")
                    )
                ):
                    # Reuse the existing pending draft and its prepared candidate intact so
                    # source_turn_id, event_id, and candidate_bytes_hash never drift apart.
                    if prepared_candidate is not None and not existing.get("prepared_candidate"):
                        if prepared_candidate.get("source_turn_id") != existing.get("source_turn_id"):
                            continue
                        persist(existing_path, existing)
                    return existing_path, False, existing
            if path.exists():
                return path, False, json.loads(path.read_text(encoding="utf-8"))
            skill_pending, project_pending = self._pending_counts_unlocked(skill_id)
            if skill_pending >= MAX_PENDING_DRAFTS_PER_SKILL:
                raise ValueError(
                    f"Active pending draft limit exceeded for {skill_id}: "
                    f"{skill_pending}/{MAX_PENDING_DRAFTS_PER_SKILL}"
                )
            if project_pending >= MAX_PENDING_DRAFTS_PROJECT:
                raise ValueError(
                    f"Project active pending draft limit exceeded: "
                    f"{project_pending}/{MAX_PENDING_DRAFTS_PROJECT}"
                )
            record = dict(draft)
            persist(path, record)
            return path, True, record

    def save(self, draft: dict) -> tuple[Path, bool]:
        """Persist a draft idempotently while enforcing pending draft caps."""
        path, created, _ = self.save_or_reuse(draft)
        return path, created

    def set_status(
        self,
        draft_id: str,
        status: str,
        *,
        expected_status: str | None = None,
    ) -> dict:
        """Transition a draft to archived or rejected so it exits active pending counts."""
        if status not in {"archived", "rejected"}:
            raise ValueError("Draft status transition must be archived or rejected")
        path = self._path(draft_id)
        with file_lock(self.root / ".drafts.lock"):
            draft = json.loads(path.read_text(encoding="utf-8"))
            current_status = (draft.get("review") or {}).get("status")
            if expected_status is not None and current_status != expected_status:
                raise ValueError(
                    f"invalid_state: Draft {draft_id} status is {current_status!r}, "
                    f"expected {expected_status!r}"
                )
            draft["review"] = {**(draft.get("review") or {}), "status": status}
            atomic(path, json.dumps(draft, ensure_ascii=False, indent=2, sort_keys=True))
            return draft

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

    @contextmanager
    def approval_lock(self, manifest_path: Path | None):
        """Serialize replay review and manifest changes with skill publication."""
        manifest_lock = file_lock(manifest_path.parent / ".manifest.lock") if manifest_path else nullcontext()
        with file_lock(self.root / ".drafts.lock"), manifest_lock:
            yield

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
        reconstruction: dict | None = None,
        expected_snapshot: dict | None = None,
        live_baseline_check: Callable[[dict], None] | None = None,
    ) -> dict:
        """Approve a replay draft with explicit verified assertions and register it idempotently."""
        from weyra.skill_judge import (
            _manifest_case_key,
            _manifest_cases,
            _task_fingerprint,
        )

        if split != "development":
            raise ValueError("Approved replay draft split must be development")
        if role not in {"affected", "protected"}:
            raise ValueError("Approved replay draft role must be affected or protected")
        mpath = Path(manifest_path)
        reject_symlinks(mpath)
        draft_path = self._path(draft_id)
        with self.approval_lock(mpath):
            draft = json.loads(draft_path.read_text(encoding="utf-8"))
            status = (draft.get("review") or {}).get("status")
            if expected_snapshot is not None:
                prepared = draft.get("prepared_candidate") or {}
                if (
                    expected_snapshot.get("draft_id") != draft.get("id")
                    or expected_snapshot.get("review_status") != status
                    or expected_snapshot.get("candidate_bytes_hash") != prepared.get("candidate_bytes_hash")
                    or expected_snapshot.get("proposal_hash") != prepared.get("proposal_hash")
                    or expected_snapshot.get("baseline_identity") != prepared.get("baseline_identity")
                ):
                    raise ValueError(
                        "stale_draft: Draft, candidate, or baseline changed since review opened"
                    )
            if live_baseline_check is not None:
                live_baseline_check(draft)
            if status not in {"pending", "approved"}:
                raise ValueError("Only pending or previously approved drafts can be approved")
            if draft.get("prepared_candidate") and role == "protected":
                raise ValueError("A replay draft with a staged repair candidate must use role='affected'")
            case = json.loads(_json(draft["case"]))
            if reconstruction is not None:
                prompt, files, writable = _reconstruction_inputs(reconstruction)
                case.update(
                    prompt=prompt, files=files, replay_kind="reconstructed",
                    rubric="", output_mode="text", expected_artifacts={},
                    hard_constraints={
                        "protected_input_paths": sorted(set(files) - set(writable)),
                        "writable_input_paths": writable,
                    },
                )
                case.pop("criteria", None)
                case.pop("deterministic_only", None)
                case["input_fingerprint"] = _task_fingerprint(case, normalize_paths=True)
            elif not draft.get("replayable") and not (
                status == "approved" and case.get("replay_kind") == "reconstructed"
            ):
                raise ValueError(f"Replay draft {draft_id} requires a reconstruction")
            case["split"] = split
            case["role"] = role
            if expected_artifacts is not None:
                case["expected_artifacts"] = dict(expected_artifacts)
            if expected_semantic_artifacts is not None:
                case.setdefault("hard_constraints", {})["expected_semantic_artifacts"] = dict(
                    expected_semantic_artifacts
                )
            artifact_paths = list(case.get("expected_artifacts", ())) + list(
                (case.get("hard_constraints") or {}).get("expected_semantic_artifacts", ())
            )
            if artifact_paths:
                hc = case.setdefault("hard_constraints", {})
                for key in ("required_output_paths", "allowed_output_paths"):
                    existing_paths = list(hc.get(key) or ())
                    for path_str in artifact_paths:
                        if path_str not in existing_paths:
                            existing_paths.append(path_str)
                    hc[key] = existing_paths
                if not rubric and not criteria:
                    case["output_mode"] = "files"
            if rubric is not None:
                case["rubric"] = rubric
            if criteria is not None:
                case["criteria"] = list(criteria)
            if deterministic_only is not None:
                case["deterministic_only"] = deterministic_only
            semantic = case.get("hard_constraints", {}).get("expected_semantic_artifacts", {})
            has_oracle = bool(case.get("expected_artifacts") or any(value != {} for value in semantic.values()))
            has_criteria = bool(str(case.get("rubric", "")).strip() or case.get("criteria"))
            if not has_oracle and (not has_criteria or case.get("deterministic_only") is True):
                raise ValueError("Approving a replay draft requires explicit verified acceptance criteria")

            # Validate the candidate case against strict scoped manifest rules before writing.
            _manifest_cases({"cases": [case]}, require_scoped=True)

            if mpath.exists():
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
            else:
                manifest = {"cases": []}
            case_key = _manifest_case_key(manifest)
            live_cases = _manifest_cases(manifest, require_scoped=True)
            reconstructed = case.get("replay_kind") == "reconstructed"
            case_fp = _task_fingerprint(case, normalize_paths=True)
            for existing in live_cases:
                if existing["skill_id"] != case["skill_id"] or existing.get("archived") is True:
                    continue
                if _task_fingerprint(existing, normalize_paths=True) != case_fp:
                    continue
                if existing["split"] == "test":
                    raise ValueError(f"Replay case overlaps test case {existing['id']}")
                if existing["split"] == "validation":
                    if existing.get("role") == "protected":
                        raise ValueError(f"Replay case overlaps protected validation case {existing['id']}")
                    if reconstructed:
                        raise ValueError(f"Reconstruction overlaps validation case {existing['id']}")
                    raise ValueError(
                        f"Replay case overlaps active validation case {existing['id']}; "
                        "archive it first with archive-case before approving"
                    )
            cases = manifest[case_key]
            registered = next((
                existing for existing in cases
                if existing.get("archived") is not True
                and (
                    existing.get("id") == case["id"] or (
                        not reconstructed
                        and existing.get("replay_kind") != "reconstructed"
                        and existing.get("skill_id") == case["skill_id"]
                        and existing.get("split") == case["split"]
                        and existing.get("input_fingerprint") == case.get("input_fingerprint")
                        and case.get("input_fingerprint")
                    )
                )
            ), None)
            if registered is None:
                cases.append(case)
                _manifest_cases(manifest, require_scoped=True)
                atomic(mpath, json.dumps(manifest, ensure_ascii=False, indent=2))
            else:
                identity_fields = {"id", "source_turn_id"}
                if case.get("replay_kind", "captured") == registered.get("replay_kind", "captured"):
                    identity_fields.add("replay_kind")
                if {k: v for k, v in registered.items() if k not in identity_fields} != {
                    k: v for k, v in case.items() if k not in identity_fields
                }:
                    raise ValueError("Registered replay case differs from the approved assertions")
                case = registered
            draft["review"] = {
                "status": "approved",
                "registered_split": split,
                "registered_role": role,
                "approved_case_id": case["id"],
                "approved_case_hash": _hash(case),
            }
            draft["case"] = case
            atomic(draft_path, json.dumps(draft, ensure_ascii=False, indent=2, sort_keys=True))
            return {"status": "duplicate" if registered is not None else "registered", "case": case, "draft": draft}


def init_manifest(project: Path | str, manifest_path: Path | str) -> Path:
    """Atomically initialize an empty scoped validation manifest inside the project."""
    project_root = Path(project).resolve()
    raw = Path(manifest_path)
    target = raw if raw.is_absolute() else (project_root / raw)
    reject_symlinks(target)
    resolved = target.resolve()
    if not resolved.is_relative_to(project_root):
        raise ValueError("Validation manifest must be inside the project")
    if resolved.exists():
        raise ValueError(f"Validation manifest already exists: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(resolved.parent / ".manifest.lock"):
        if resolved.exists():
            raise ValueError(f"Validation manifest already exists: {resolved}")
        atomic(resolved, json.dumps({"scoped": True, "cases": []}, ensure_ascii=False, indent=2), exclusive=True)
    return resolved


def archive_manifest_case(manifest_path: Path | str, case_id: str) -> dict:
    """Mark a manifest case as archived so it exits active window selection and capacity counts."""
    from weyra.skill_judge import _manifest_case_key, _manifest_cases

    mpath = Path(manifest_path)
    reject_symlinks(mpath)
    with file_lock(mpath.parent / ".manifest.lock"):
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        case_key = _manifest_case_key(manifest)
        _manifest_cases(manifest, require_scoped=True)
        target = next((item for item in manifest[case_key] if item.get("id") == case_id), None)
        if target is None:
            raise KeyError(f"Validation case not found: {case_id}")
        target["archived"] = True
        _manifest_cases(manifest, require_scoped=True)
        atomic(mpath, json.dumps(manifest, ensure_ascii=False, indent=2))
        return target


def _resolve_manifest_path(project: Path, manifest_arg: Path | None) -> Path:
    if manifest_arg is not None:
        mpath = manifest_arg if manifest_arg.is_absolute() else (project / manifest_arg)
    else:
        from weyra.config import load_config
        cfg = load_config(project)
        configured = cfg.skill_evolution.get("validation_manifest")
        if not isinstance(configured, str) or not configured:
            raise ValueError("A validation_manifest path is required (pass --manifest or configure weyra.toml)")
        mpath = Path(configured) if Path(configured).is_absolute() else (project / configured)
    reject_symlinks(mpath)
    resolved = mpath.resolve()
    if not resolved.is_relative_to(project.resolve()):
        raise ValueError("Validation manifest must be inside the project")
    return resolved


def build_resume_context(
    project: Path,
    session,
    permission_mode: str,
    draft_id: str,
    *,
    token_limit: int = 20000,
):
    """Create a resume Budget and RunContext whose shared scope caps main and skill_judge calls."""
    from weyra.runtime_state import Budget, RunContext

    budget = Budget(maintenance_limit=token_limit)
    budget.attach(session)
    ctx = RunContext(project, session, budget, permission_mode)
    ctx.budget_scope = "skill-maintenance-resume-" + draft_id
    budget.set_scope_limit(
        ctx.budget_scope,
        budget.maintenance_limit if budget.maintenance_limit is not None else token_limit,
    )
    return budget, ctx


def has_valid_skill_judge_route(runtime) -> bool:
    """Return True iff `runtime` satisfies `SkillJudge.__init__` route constraints."""
    if runtime is None:
        return False
    routes = getattr(runtime, "routes", {})
    model = routes.get("skill_judge") if isinstance(routes, dict) else None
    if model is None or not getattr(model, "model_id", None):
        return False
    if "skill_judge" in getattr(runtime, "inherited_purposes", set()):
        return False
    if getattr(runtime, "fallbacks", {}).get("skill_judge"):
        return False
    return callable(getattr(runtime, "complete", None))


def check_judge_requirements(
    manifest_path: Path | str | None,
    candidate_case: dict | None = None,
    *,
    runtime=None,
) -> dict:
    """Check judge route requirements using exact `SkillValidationGate.__init__` semantics.

    Includes manifest global default `rubric` and all non-`test` cases (including archived cases),
    matching `SkillValidationGate.__init__` verbatim so UI/Service preflight never diverges from
    gate initialization.
    """
    from weyra.skill_judge import _is_deterministic_case, _manifest_cases

    manifest: dict = {"cases": []}
    if manifest_path is not None:
        mpath = Path(manifest_path)
        reject_symlinks(mpath)
        if mpath.exists():
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
    default_rubric = str(manifest.get("rubric", "")).strip()
    existing_cases = _manifest_cases(manifest, require_scoped=True)
    if default_rubric:
        existing_cases = [{"rubric": default_rubric, **case} for case in existing_cases]

    manifest_needs_judge = any(
        case.get("split") != "test" and not _is_deterministic_case(case)
        for case in existing_cases
    )
    new_case_needs_judge = False
    if candidate_case is not None:
        effective_candidate = (
            {"rubric": default_rubric, **candidate_case} if default_rubric else dict(candidate_case)
        )
        new_case_needs_judge = not _is_deterministic_case(effective_candidate)

    has_judge = has_valid_skill_judge_route(runtime)
    requires_judge = manifest_needs_judge or new_case_needs_judge
    return {
        "manifest_needs_judge": manifest_needs_judge,
        "new_case_needs_judge": new_case_needs_judge,
        "requires_judge": requires_judge,
        "has_skill_judge": has_judge,
        "missing_judge": requires_judge and not has_judge,
        "default_rubric": default_rubric,
    }


def preview_validation_scope(
    project: Path | str,
    draft: dict,
    manifest_path: Path | str | None,
    *,
    runtime,
    gate_metric: str = "hard",
    mixed_weight: float = 0.5,
    token_limit: int = 20000,
) -> dict:
    """Compute a read-only preview of expected validation scope reusing `SkillValidationGate` rules."""
    from weyra.runtime_state import Budget
    from weyra.skill_judge import SkillValidationGate, _manifest_cases, _task_fingerprint

    prepared = draft.get("prepared_candidate") if isinstance(draft.get("prepared_candidate"), dict) else {}
    skill_id = str(prepared.get("name") or draft.get("skill_id") or "")
    evolution_mode = str(prepared.get("evolution_mode") or "maintenance")
    draft_id = str(draft.get("id") or "")
    approved_case_id = str((draft.get("review") or {}).get("approved_case_id") or draft_id)

    base: dict = {
        "current_repair_count": 1,
        "historical_development_count": 0,
        "independent_validation_count": 0,
        "independent_affected_count": 0,
        "independent_protected_count": 0,
        "evolution_mode": evolution_mode,
        "token_limit": token_limit,
        "manifest_needs_judge": False,
        "has_skill_judge": has_valid_skill_judge_route(runtime),
        "blocked_reason": "",
        "is_estimate": True,
    }
    if manifest_path is None:
        base["blocked_reason"] = "missing_validation_manifest"
        return base

    mpath = Path(manifest_path)
    reject_symlinks(mpath)
    if not mpath.exists():
        return base

    try:
        judge_info = check_judge_requirements(mpath, None, runtime=runtime)
    except (OSError, ValueError, TypeError) as err:
        base["blocked_reason"] = str(err)
        return base

    base["manifest_needs_judge"] = judge_info["manifest_needs_judge"]
    base["has_skill_judge"] = judge_info["has_skill_judge"]

    exclude_turn_id = prepared.get("exclude_turn_id") or draft.get("source_turn_id")
    exclude_fp = prepared.get("exclude_task_fingerprint")
    if "exclude_task_fingerprint" not in prepared and isinstance(draft.get("case"), dict):
        exclude_fp = _task_fingerprint(draft["case"])

    if judge_info["manifest_needs_judge"] and not judge_info["has_skill_judge"]:
        base["blocked_reason"] = "missing_skill_judge_route"
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            cases = _manifest_cases(manifest, require_scoped=True)
            active_dev = [
                c for c in cases
                if c.get("archived") is not True
                and c["split"] == "development"
                and c["skill_id"] == skill_id
                and c["id"] != approved_case_id
            ]
            active_val = [
                c for c in cases
                if c.get("archived") is not True
                and c["split"] == "validation"
                and c["skill_id"] == skill_id
            ]
            base["historical_development_count"] = len(active_dev)
            base["independent_validation_count"] = len(active_val)
            base["independent_affected_count"] = sum(1 for c in active_val if c.get("role") == "affected")
            base["independent_protected_count"] = sum(1 for c in active_val if c.get("role") == "protected")
        except (OSError, ValueError, TypeError):
            pass
        return base

    try:
        gate = SkillValidationGate(
            runtime,
            Budget(maintenance_limit=token_limit),
            mpath,
            gate_metric=gate_metric,
            mixed_weight=mixed_weight,
        )
        manifest_window = gate.freeze_manifest()
        if manifest_window.reason:
            base["blocked_reason"] = manifest_window.reason
            return base
        val_plan = gate.resolve_plan(
            skill_id,
            splits=("validation",),
            window=manifest_window,
            exclude_turn_id=exclude_turn_id,
            exclude_task_fingerprint=exclude_fp,
            allow_empty=(evolution_mode == "maintenance"),
            require_affected=(evolution_mode == "optimization"),
        )
        dev_plan = gate.resolve_plan(
            skill_id,
            splits=("development",),
            window=manifest_window,
            allow_empty=True,
        )
        hist_dev = [c for c in dev_plan.cases if c.get("id") != approved_case_id]
        base["historical_development_count"] = len(hist_dev)
        base["independent_validation_count"] = len(val_plan.cases)
        base["independent_affected_count"] = sum(1 for c in val_plan.cases if c.get("role") == "affected")
        base["independent_protected_count"] = sum(1 for c in val_plan.cases if c.get("role") == "protected")
        base["blocked_reason"] = val_plan.reason or dev_plan.reason or ""
    except (OSError, ValueError, TypeError) as err:
        base["blocked_reason"] = str(err)
    return base


async def resume_replay_draft(
    project: Path | str,
    draft_id: str,
    manifest_path: Path | str,
    *,
    runtime,
    permission_mode: str,
    owns_runtime: bool = False,
    token_limit: int = 20000,
    gate_metric: str = "hard",
    mixed_weight: float = 0.5,
) -> dict:
    """Execute `EvolutionStore.resume_draft()` using isolated Session, Budget, and RunContext.

    Shared by both CLI (`python -m weyra.skill_replay resume`) and `WeyraAppService`.
    `permission_mode` must be passed explicitly (never implicitly escalated), and `runtime`
    is closed only when `owns_runtime=True`. `SkillValidationGate` snapshots routes, fallbacks,
    parameters, and context policy on initialization.
    """
    from weyra.session import SessionStore
    from weyra.skill_evolution import EvolutionStore
    from weyra.skill_judge import SkillValidationGate
    from weyra.skills import SkillStore

    project_root = Path(project).resolve()
    mpath = Path(manifest_path)
    reject_symlinks(mpath)
    try:
        session = SessionStore(project=project_root)
        try:
            budget, ctx = build_resume_context(
                project_root,
                session,
                permission_mode,
                draft_id,
                token_limit=token_limit,
            )
            try:
                gate = SkillValidationGate(
                    runtime,
                    budget,
                    mpath,
                    session=session,
                    gate_metric=gate_metric,
                    mixed_weight=mixed_weight,
                )
                store = EvolutionStore(SkillStore(project_root), session=session)
                return await store.resume_draft(
                    draft_id,
                    gate,
                    permission_mode=permission_mode,
                    run_context=ctx,
                )
            finally:
                await ctx.close()
        finally:
            session.close()
    finally:
        if owns_runtime and runtime is not None:
            await runtime.close()


def main(argv: list[str] | None = None) -> int:
    """Host CLI for listing, approving, archiving, and resuming replay drafts (zero optimizer calls)."""
    parser = argparse.ArgumentParser(prog="python -m weyra.skill_replay", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-manifest", help="Initialize an empty scoped validation manifest inside the project")
    p_init.add_argument("--project", type=Path, default=Path.cwd())
    p_init.add_argument("--manifest", type=Path, required=True)

    p_list = sub.add_parser("list", help="List replay drafts and active pending counts")
    p_list.add_argument("--project", type=Path, default=Path.cwd())
    p_list.add_argument("--skill")
    p_list.add_argument("--status", choices=sorted(VALID_DRAFT_STATUSES))

    p_approve = sub.add_parser("approve", help="Approve a replay draft with explicit verified assertions (0 model calls)")
    p_approve.add_argument("--project", type=Path, default=Path.cwd())
    p_approve.add_argument("--draft-id", required=True)
    p_approve.add_argument("--manifest", type=Path)
    p_approve.add_argument("--role", default="affected", choices=("affected", "protected"))
    p_approve.add_argument("--reconstruction-json", type=Path, metavar="PATH",
                           help="JSON file containing a standalone prompt and fixed input files")
    p_approve.add_argument("--expected-artifacts-json")
    p_approve.add_argument("--expected-semantic-json")
    p_approve.add_argument("--rubric")
    p_approve.add_argument("--criteria", nargs="+")
    p_approve.add_argument("--deterministic-only", action="store_true", default=None)

    p_resume = sub.add_parser("resume", help="Resume validation & publication of an approved draft (0 optimizer calls)")
    p_resume.add_argument("--project", type=Path, default=Path.cwd())
    p_resume.add_argument("--draft-id", required=True)
    p_resume.add_argument("--manifest", type=Path)
    p_resume.add_argument("--permission-mode", default="acceptEdits")

    p_arch_draft = sub.add_parser("archive-draft", help="Archive a draft so it exits active pending counts")
    p_arch_draft.add_argument("--project", type=Path, default=Path.cwd())
    p_arch_draft.add_argument("--draft-id", required=True)

    p_rej_draft = sub.add_parser("reject-draft", help="Reject a draft so it exits active pending counts")
    p_rej_draft.add_argument("--project", type=Path, default=Path.cwd())
    p_rej_draft.add_argument("--draft-id", required=True)

    p_arch_case = sub.add_parser("archive-case", help="Archive an active manifest case to free window capacity")
    p_arch_case.add_argument("--project", type=Path, default=Path.cwd())
    p_arch_case.add_argument("--manifest", type=Path)
    p_arch_case.add_argument("--case-id", required=True)

    args = parser.parse_args(argv)
    project = args.project.resolve()
    drafts = ReplayDraftStore(project / ".weyra" / "skill-evolution" / "replay-drafts")

    try:
        if args.command == "init-manifest":
            created_path = init_manifest(project, args.manifest)
            print(json.dumps({"status": "created", "manifest": str(created_path)}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "list":
            items = drafts.list(skill_id=args.skill, status=args.status)
            pending_total = len(drafts.list(status="pending"))
            print(json.dumps({
                "drafts": items,
                "pending_project_count": pending_total,
                "pending_project_limit": MAX_PENDING_DRAFTS_PROJECT,
                "pending_skill_limit": MAX_PENDING_DRAFTS_PER_SKILL,
            }, ensure_ascii=False, indent=2))
            return 0
        if args.command == "approve":
            mpath = _resolve_manifest_path(project, args.manifest)
            expected = json.loads(args.expected_artifacts_json) if args.expected_artifacts_json else None
            semantic = json.loads(args.expected_semantic_json) if args.expected_semantic_json else None
            reconstruction = None
            if args.reconstruction_json is not None:
                if not args.reconstruction_json.is_file():
                    raise ValueError("Reconstruction JSON path must point to a regular file")
                with args.reconstruction_json.open("rb") as handle:
                    data = handle.read(MAX_RECONSTRUCTION_JSON_BYTES + 1)
                if len(data) > MAX_RECONSTRUCTION_JSON_BYTES:
                    raise ValueError("Reconstruction JSON exceeds the input limit")
                reconstruction = json.loads(data.decode("utf-8"))
                if not isinstance(reconstruction, dict):
                    raise ValueError("Reconstruction JSON must contain an object")
            out = drafts.approve(
                args.draft_id,
                mpath,
                split="development",
                role=args.role,
                expected_artifacts=expected,
                expected_semantic_artifacts=semantic,
                rubric=args.rubric,
                criteria=args.criteria,
                deterministic_only=args.deterministic_only,
                reconstruction=reconstruction,
            )
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.command == "archive-draft":
            out = drafts.set_status(args.draft_id, "archived")
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.command == "reject-draft":
            out = drafts.set_status(args.draft_id, "rejected")
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.command == "archive-case":
            mpath = _resolve_manifest_path(project, args.manifest)
            out = archive_manifest_case(mpath, args.case_id)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.command == "resume":
            from weyra.config import load_config

            cfg = load_config(project)
            mpath = _resolve_manifest_path(project, args.manifest)
            res = asyncio.run(
                resume_replay_draft(
                    project,
                    args.draft_id,
                    mpath,
                    runtime=cfg.build_runtime(),
                    permission_mode=args.permission_mode,
                    owns_runtime=True,
                    gate_metric=cfg.skill_evolution.get("gate_metric", "hard"),
                )
            )
            res.pop("validation_report", None)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("status") == "updated" else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
