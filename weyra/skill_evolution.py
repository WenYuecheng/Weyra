"""SkillOpt 有界技能演化存储与 SkillDiff 原位防坍缩引擎 (Bounded Skill Evolution Store).

【架构定位】
本模块负责 Weyra 智能体技能（`SKILL.md`）的受控版本演化、并发冲突防护（OCC）、
语义版本号递增、历史快照归档、崩溃恢复与原子回滚。

【开源框架与学术论文溯源】
1. Microsoft SkillOpt (`microsoft/SkillOpt`, NeurIPS 2026 Spotlight, arXiv:2605.23904, MIT):
   - 有界文本补丁原语（`append` / `insert_after` / `replace` / `delete`）与受保护块隔离：
     直接调用 `weyra.skillopt_vendor.skill.apply_patch_with_report`；
   - 文本学习率编辑预算调度（`constant` / `linear` / `cosine` / `autonomous`）：
     直接调用 `weyra.skillopt_vendor.scheduler.build_scheduler`；
   - 留出验证集严格提升门禁（`accept_new_best` / `accept` / `reject`）：
     经 `SkillValidationGate` 计算得分并调用 `weyra.skillopt_vendor.gate.evaluate_gate`；
   - 被拒编辑负反馈缓冲（`rejected_edits.jsonl`）：记录未通过门禁的补丁与分差，回流优化器避坑；
   - SkillOpt-Sleep 受保护学习区（`apply_learned_edits`）：直接调用
     `weyra.skillopt_vendor.memory.apply_edits_detailed`，仅维护 `LEARNED` 区块而不触碰手写正文。
2. SkillDiff (`LitaoGuo/How-Self-Evolution-Reshapes-Skills`, arXiv:2611.25534, Nov 2026, MIT):
   - 调用 `weyra.skilldiff_vendor.items.split_items` 与 `weyra.skilldiff_vendor.skilldiff.mark`
     对模型先验未覆盖的专家知识就地标注 `**[FOCUS]**`（`annotate_skilldiff`）；
   - 未经外部验证门禁通过的补丁禁止删除或破坏 `**[FOCUS]**` 专家条目，防止向模型先验坍缩。
3. 工程可靠性（继承 Weyra 事务边界）:
   - POSIX 原子写入（`atomic`）、符号链接防逃逸（`reject_symlinks`）、`base_hash` 乐观锁、
     单调 SemVer 归档快照及 `recover()` 崩溃恢复状态机（恢复期间绝不隐式发布未落盘变更）。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import threading
from types import MappingProxyType
from typing import Sequence
import uuid

from .frontmatter import atomic, file_lock, parse_markdown, rank, reject_symlinks, sha, tokens
from .memory import memory_content_allowed
from .presentation import generate_unified_diff, strip_ansi
from .runtime_state import BudgetExceeded
from .skill_judge import (
    EXECUTOR_VERSION,
    MAX_CRITERION_TEXT,
    MAX_JUDGE_CRITERIA,
    SCORING_VERSION,
    EvolutionMode,
    SkillValidationGate,
    _VALID_MODES,
    _task_fingerprint,
    verify_validation_report,
)
from .skill_replay import (
    MAX_FILES,
    ReplayDraftStore,
    _hash as _replay_hash,
    build_replay_draft,
    contains_secret,
    replay_audit_window,
)
from .skilldiff_vendor.items import split_document, split_items
from .skilldiff_vendor.skilldiff import BODY_TYPES, mark_new_items
from .skillopt_vendor.memory import apply_edits_detailed
from .skillopt_vendor.scheduler import build_scheduler
from .skillopt_vendor.skill import apply_patch_with_report
from .skillopt_vendor.types import Edit, EditRecord, Patch
from .skills import SkillResolution, SkillSnapshot, extract_focus_items, is_skill_name, read_skill_resource

MAX_REJECTED_EDITS = 20
_VALID_OPS = frozenset({"append", "insert_after", "replace", "delete"})
_VALID_SUGGESTED_ACCEPTANCE_KINDS = frozenset({
    "criteria",
    "rubric",
    "expected_artifacts",
    "expected_semantic_artifacts",
})
_MAX_SUGGESTED_RUBRIC_CHARS = 2000
_MAX_SUGGESTED_ARTIFACT_CHARS = 16 * 1024


def _safe_suggested_artifact_path(relative: str) -> bool:
    """Validate that a suggested output artifact path is a safe relative path without secrets."""
    if not isinstance(relative, str) or not relative or len(relative) > 200:
        return False
    if any(ch in relative for ch in "\x00\\:"):
        return False
    from pathlib import PurePosixPath

    path = PurePosixPath(relative)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != relative
        or not {"..", ".weyra", ".git"}.isdisjoint(path.parts)
        or any(part.startswith(".env") for part in path.parts)
        or (len(path.parts) == 1 and path.name in {"AGENTS.md", "WEYRA.md"})
        or contains_secret(relative)
    ):
        return False
    return True


def parse_suggested_acceptance(proposal: dict | None) -> tuple[dict | None, str | None]:
    """Parse and sanitize optional untrusted `suggested_acceptance` from an optimizer proposal.

    Malformed or unsafe suggestions are ignored with a non-fatal warning so valid skill patches
    are never discarded, and historical proposals without this field remain fully compatible.

    Args:
        proposal: Optimizer JSON proposal mapping.

    Returns:
        tuple[dict | None, str | None]: `(normalized_suggestion, warning_message)`.
    """
    if not isinstance(proposal, dict) or "suggested_acceptance" not in proposal:
        return None, None
    raw = proposal.get("suggested_acceptance")
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "AI 建议验收条件格式无效，请手动填写。"
    kind = raw.get("kind", raw.get("type"))
    if kind not in _VALID_SUGGESTED_ACCEPTANCE_KINDS:
        return None, "AI 建议验收方式不受支持，请手动选择并填写。"

    if kind == "criteria":
        items = raw.get("criteria")
        if not isinstance(items, list) or not items:
            return None, "AI 建议的自然语言检查条件为空或格式无效，请手动填写。"
        cleaned: list[str] = []
        seen: set[str] = set()
        for entry in items:
            if not isinstance(entry, str):
                return None, "AI 建议的自然语言检查条件包含非文本项，请手动填写。"
            text = strip_ansi(entry).strip()
            if not text or len(text) > MAX_CRITERION_TEXT:
                return None, "AI 建议的检查条件为空或超出长度限制，请手动填写。"
            if contains_secret(text):
                return None, "AI 建议的检查条件包含敏感信息，已忽略，请手动填写。"
            if text not in seen:
                seen.add(text)
                cleaned.append(text)
        if not cleaned or len(cleaned) > MAX_JUDGE_CRITERIA:
            return None, f"AI 建议的检查条件数量需在 1～{MAX_JUDGE_CRITERIA} 条之间，请手动填写。"
        return {"kind": "criteria", "criteria": cleaned}, None

    if kind == "rubric":
        rubric = raw.get("rubric")
        if not isinstance(rubric, str):
            return None, "AI 建议的综合验收要求格式无效，请手动填写。"
        text = strip_ansi(rubric).strip()
        if not text or len(text) > _MAX_SUGGESTED_RUBRIC_CHARS:
            return None, "AI 建议的综合验收要求为空或过长，请手动填写。"
        if contains_secret(text):
            return None, "AI 建议的综合验收要求包含敏感信息，已忽略，请手动填写。"
        return {"kind": "rubric", "rubric": text}, None

    if kind == "expected_artifacts":
        artifacts = raw.get("expected_artifacts")
        if not isinstance(artifacts, dict) or not artifacts or len(artifacts) > MAX_FILES:
            return None, "AI 建议的固定文件答案格式无效，请手动填写。"
        cleaned_map: dict[str, str] = {}
        for rel, content in artifacts.items():
            if not _safe_suggested_artifact_path(rel) or not isinstance(content, str):
                return None, "AI 建议的固定文件答案路径或内容无效，请手动填写。"
            if "\x00" in content or len(content) > _MAX_SUGGESTED_ARTIFACT_CHARS or contains_secret(content):
                return None, "AI 建议的固定文件答案超出安全限制，已忽略，请手动填写。"
            cleaned_map[rel] = strip_ansi(content)
        return {"kind": "expected_artifacts", "expected_artifacts": cleaned_map}, None

    semantic = raw.get("expected_semantic_artifacts")
    if not isinstance(semantic, dict) or not semantic or len(semantic) > MAX_FILES:
        return None, "AI 建议的 JSON 字段断言格式无效，请手动填写。"
    cleaned_sem: dict[str, object] = {}
    for rel, spec in semantic.items():
        if not _safe_suggested_artifact_path(rel) or not isinstance(spec, dict) or not spec:
            return None, "AI 建议的 JSON 字段断言路径或结构无效，请手动填写。"
        try:
            serialized = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return None, "AI 建议的 JSON 字段断言不可序列化，请手动填写。"
        if len(serialized) > _MAX_SUGGESTED_ARTIFACT_CHARS or contains_secret(serialized):
            return None, "AI 建议的 JSON 字段断言超出安全限制，已忽略，请手动填写。"
        cleaned_sem[rel] = json.loads(serialized)
    return {"kind": "expected_semantic_artifacts", "expected_semantic_artifacts": cleaned_sem}, None


class _DeferredPublicationError(ValueError):
    """Raised when a live window/regression drift requires deferring rather than conflict."""


def _snapshot_text(raw: bytes) -> str:
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _snapshot_digest(raw: bytes, byte_hash: bool) -> str:
    return hashlib.sha256(raw).hexdigest() if byte_hash else sha(_snapshot_text(raw))


def compute_lexical_prior_coverage(
    raw_skill: str,
    prior_texts: Sequence[str],
    *,
    threshold: float = 0.45,
) -> dict[str, int]:
    """基于词法覆盖率统计每个 SkillDiff 原子条目在模型先验样本中的命中次数（零 API 离线可用）。

    对齐 `LitaoGuo/How-Self-Evolution-Reshapes-Skills` 的 `coverage[item_id]` 接口格式，
    返回供 `skilldiff.mark(original, items, coverage)` 直接消费的 `{item_id: hit_count}` 字典。
    """
    items = split_items(raw_skill)
    prior_token_sets = [set(tokens(text)) for text in prior_texts if isinstance(text, str) and text.strip()]
    coverage: dict[str, int] = {}
    for item in items:
        if item["type"] not in BODY_TYPES:
            continue
        item_tokens = set(tokens(item["text"]))
        if not item_tokens:
            coverage[item["id"]] = 0
            continue
        hits = 0
        for ptokens in prior_token_sets:
            overlap = len(item_tokens & ptokens) / len(item_tokens)
            if overlap >= threshold:
                hits += 1
        coverage[item["id"]] = hits
    return coverage


def _normalize_edit(edit: Edit | dict) -> Edit:
    """将输入字典或 Edit 对象规整化为标准 `SkillOpt` `Edit`（`append`/`insert_after`/`replace`/`delete`）。"""
    if isinstance(edit, Edit):
        op = edit.op
        target = edit.target
        content = edit.content
    elif isinstance(edit, dict):
        op = edit.get("op", edit.get("type", ""))
        target = edit.get("target", "")
        content = edit.get("content", "")
    else:
        raise ValueError("Unsupported edit")
    if op not in _VALID_OPS:
        raise ValueError(f"Unsupported edit op: {op!r}")
    if not isinstance(target, str) or not isinstance(content, str):
        raise ValueError("Edit target and content must be strings")
    if op in {"append", "insert_after"} and not content.strip():
        raise ValueError("Append/insert_after edit requires non-empty content")
    if op in {"replace", "delete"} and not target:
        raise ValueError("Replace/delete edit requires target")
    if op == "replace" and not content.strip():
        raise ValueError("Replace edit requires content; use op='delete' to remove text")
    return Edit(op=op, content=content, target=target)


class EvolutionStore:
    """SkillOpt + SkillDiff 驱动的技能演化存储与维护管理器 (Evolution Store)."""

    def __init__(
        self,
        skills,
        state_dir=None,
        session=None,
        *,
        lr_scheduler: str = "constant",
        max_lr: int = 4,
        min_lr: int = 2,
        total_steps: int = 10,
        gate_metric: str = "hard",
        max_edit_bytes: int = 4096,
    ):
        self.skills = skills
        self.root = Path(state_dir) if state_dir else skills.root / ".weyra" / "skill-evolution"
        reject_symlinks(self.root)
        self.root = self.root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._async_locks = {}
        self.session = session
        self._session_events = {
            self._event_key(record.get("data", {}))
            for record in getattr(session, "records", ())
            if record.get("kind") == "skill_evolution"
        }
        self.legacy_roots = [] if state_dir else [skills.root / ".weyra" / "evolution"]
        self.recovery_results = []
        self.auxiliary_errors = []
        self.scheduler = build_scheduler(
            lr_scheduler, max_lr=max_lr, min_lr=min_lr, total_steps=total_steps
        )
        self.gate_metric = gate_metric
        if type(max_edit_bytes) is not int or max_edit_bytes < 1:
            raise ValueError("max_edit_bytes must be a positive integer")
        self.max_edit_bytes = max_edit_bytes
        self._step_counts: dict[str, int] = {}
        self.drafts = ReplayDraftStore(self.root / "replay-drafts")
        self.recover()

    def _key(self, name: str) -> str:
        try:
            path = self.skills.load(name).path
        except (KeyError, ValueError):
            path = self.skills.root / ".weyra" / "skills" / name / "SKILL.md"
        return sha(str(path.resolve()) + "\0" + name)

    def _dir(self, name: str, skill_path: str | None = None) -> Path:
        key = sha(skill_path + "\0" + name) if skill_path else self._key(name)
        folder = self.root / key
        reject_symlinks(folder)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @staticmethod
    def _event_key(event: dict) -> tuple:
        return (
            event.get("event_id"),
            event.get("status"),
            event.get("skill_path"),
            event.get("recovered", False),
            event.get("attempt_id"),
        )

    def _mirror_event(self, event: dict) -> None:
        key = self._event_key(event)
        if self.session is not None and key not in self._session_events:
            self.session.append("skill_evolution", dict(event), checkpoint=True)
            self._session_events.add(key)

    def _record_in(self, folder: Path, event: dict) -> None:
        self._append_record(folder / "provenance.jsonl", event)
        self._mirror_event(event)

    @staticmethod
    def _append_record(path: Path, event: dict) -> None:
        reject_symlinks(path)
        record = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        with path.open("ab+") as output:
            if output.seek(0, os.SEEK_END):
                output.seek(-1, os.SEEK_END)
                if output.read(1) != b"\n":
                    record = b"\n" + record
            output.write(record)
            output.flush()
            os.fsync(output.fileno())

    def _record(self, name: str, event: dict) -> None:
        folder = self._dir(name, event.get("skill_path"))
        with file_lock(folder / ".audit.lock"):
            self._record_in(folder, event)

    def _read_records(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        reject_symlinks(path)
        records = []
        with path.open("rb") as source:
            for line in source:
                try:
                    event = json.loads(line.decode("utf-8"))
                    if isinstance(event, dict):
                        records.append(event)
                except ValueError:
                    self.auxiliary_errors.append(
                        "Incomplete skill evolution audit record: " + str(path)
                    )
        return records

    def history(self, name: str) -> list[dict]:
        """聚合查询指定技能的演化审计历史轨迹。"""
        return self._history_for(self._key(name))

    def _history_for(self, key: str, *, reconcile: bool = False) -> list[dict]:
        records = []
        for root in [*self.legacy_roots, self.root]:
            path = root / key / "provenance.jsonl"
            records.extend(self._reconcile_audit(path) if reconcile else self._read_records(path))
        return records

    def recover(self) -> list[dict]:
        """启动阶段确定性崩溃恢复：绝不隐式发布未确认落盘的 `prepared` 提议。"""
        with self._lock, file_lock(self.root / ".publish.lock"):
            for root in [*self.legacy_roots, self.root]:
                if not root.exists():
                    continue
                try:
                    reject_symlinks(root)
                    paths = sorted(root.glob("*/provenance.jsonl"))
                except (OSError, ValueError) as error:
                    self.auxiliary_errors.append(str(error))
                    continue
                for path in paths:
                    try:
                        self._reconcile_audit(path, mirror=True)
                    except (OSError, ValueError, TypeError) as error:
                        self.auxiliary_errors.append(str(error))
        return list(self.recovery_results)

    @staticmethod
    def _pending_publications(records: list[dict]) -> list[dict]:
        pending = {}
        for event in records:
            status = event.get("status")
            key = (event.get("event_id"), event.get("attempt_id"))
            if status == "prepared":
                pending[key] = event
            elif status in {"updated", "rejected", "discarded", "interrupted", "conflict"}:
                pending.pop(key, None)
        return list(pending.values())

    def _reconcile_audit(self, path: Path, *, mirror: bool = False) -> list[dict]:
        """Reconcile pending transactions while the caller holds the publication lock."""
        if not path.exists():
            return []
        with file_lock(path.parent / ".audit.lock"):
            records = self._read_records(path)
            if mirror:
                for event in records:
                    try:
                        self._mirror_event(event)
                    except Exception as error:
                        self.auxiliary_errors.append(str(error))
            pending = self._pending_publications(records)
            for event in pending:
                self.recovery_results.append(self._recover_prepared(path.parent, event))
            return self._read_records(path) if pending else records

    def _recover_prepared(self, folder: Path, event: dict) -> dict:
        result = {**event, "recovered": True, "auxiliary_errors": []}
        try:
            recorded_path = event.get("skill_path")
            if not isinstance(recorded_path, str) or not Path(recorded_path).is_absolute():
                result.update(
                    status="interrupted",
                    reason="Prepared audit lacks an exact skill_path; publication was not inferred",
                )
            else:
                skill_path = Path(recorded_path)
                reject_symlinks(skill_path)
                allowed = [Path(directory).resolve() for directory in self.skills.skill_dirs]
                if skill_path.name != "SKILL.md" or not any(
                    skill_path.resolve().is_relative_to(directory) for directory in allowed
                ):
                    raise ValueError("Prepared skill path is outside configured skill directories")
                expected_key = sha(str(skill_path.resolve()) + "\0" + event.get("name", ""))
                if folder.name != expected_key:
                    raise ValueError("Prepared skill path does not match audit identity")
                current = skill_path.read_bytes() if skill_path.exists() else None
                current_hash = _snapshot_digest(current, bool(event.get("byte_hash"))) if current is not None else None
                if current_hash == event.get("content_hash") and current is not None:
                    version = event.get("version", "")
                    if len(version.split(".")) != 3 or not all(
                        part.isdigit() for part in version.split(".")
                    ):
                        raise ValueError("Prepared version is invalid")
                    snapshot = folder / (version + ".md")
                    if (
                        event.get("snapshot_path")
                        and Path(event["snapshot_path"]).resolve() != snapshot.resolve()
                    ):
                        raise ValueError("Prepared snapshot path does not match audit identity")
                    if event.get("snapshot_hash", current_hash) != current_hash:
                        raise ValueError("Prepared snapshot hash does not match published skill")
                    result["snapshot_path"] = str(snapshot.resolve())
                    result["status"] = "updated"
                    try:
                        self._write_archive(snapshot, current)
                    except Exception as error:
                        result["status"] = "recovery_pending"
                        result["auxiliary_errors"].append(str(error))
                elif current is None or current_hash == event.get("base_hash"):
                    result.update(
                        status="interrupted",
                        reason="Prepared edit was not published; original file was preserved",
                    )
                else:
                    result.update(
                        status="conflict",
                        reason="Skill content changed after preparation; file was preserved",
                    )
        except (OSError, ValueError, TypeError) as error:
            result.update(status="conflict", reason="Prepared edit could not be safely recovered")
            result["auxiliary_errors"].append(str(error))
        try:
            self._record_in(folder, result)
        except Exception as error:
            result["auxiliary_errors"].append(str(error))
        return result

    def _completed(self, name: str, event_id: str) -> dict | None:
        return self._completed_for(self._key(name), event_id)

    def _completed_for(self, key: str, event_id: str) -> dict | None:
        with self._lock, file_lock(self.root / ".publish.lock"):
            records = self._history_for(key, reconcile=True)
        return next((event for event in reversed(records)
                     if event.get("event_id") == event_id and event.get("status") == "updated"), None)

    def _reject(self, name: str, event_id: str, reason: str, record: bool = True) -> dict:
        result = {
            "status": "rejected",
            "event_id": event_id,
            "reason": reason,
            "failure_kind": "failure_to_apply",
        }
        try:
            if record:
                self._record(name, result)
        except Exception as error:
            result["auxiliary_errors"] = [str(error)]
        return result

    def rejected_edits(self, name: str, limit: int = 5) -> list[dict]:
        """读取 SkillOpt 被拒编辑缓冲 (`rejected_edits.jsonl`) 中的近期记录。"""
        folder = self._dir(name)
        path = folder / "rejected_edits.jsonl"
        if not path.exists():
            return []
        reject_symlinks(path)
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    records.append(item)
            except ValueError:
                self.auxiliary_errors.append("Incomplete rejected edit record: " + str(path))
        return records[-limit:] if limit > 0 else []

    def _save_rejected_edit(self, name: str, entry: dict) -> None:
        """将未通过门禁或违反 SkillDiff 保护的候选补丁写入 `rejected_edits.jsonl`。"""
        folder = self._dir(name)
        path = folder / "rejected_edits.jsonl"
        reject_symlinks(path)
        sanitized = {
            "event_id": str(entry.get("event_id", ""))[:64],
            "reason": str(entry.get("reason", ""))[:240],
            "gate_action": str(entry.get("gate_action", "reject"))[:32],
            "current_score": entry.get("current_score"),
            "candidate_score": entry.get("candidate_score"),
            "edits_summary": str(entry.get("edits_summary", ""))[:800],
            "failed_cases": list(entry.get("failed_cases", ()))[:8],
            "skill_version": str(entry.get("skill_version", "unknown"))[:32],
            "time": datetime.now(timezone.utc).isoformat(),
        }
        with file_lock(folder / ".rejected.lock"):
            existing = self.rejected_edits(name, limit=MAX_REJECTED_EDITS)
            trimmed = [*existing, sanitized][-MAX_REJECTED_EDITS:]
            payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in trimmed)
            atomic(path, payload)

    def rejected_edits_prompt(self, name: str, limit: int = 5) -> str:
        """格式化近期被拒编辑摘要，供 SkillOpt 优化器在后续迭代中避开已知失败方向。"""
        items = self.rejected_edits(name, limit=limit)
        if not items:
            return ""
        lines = []
        for item in items:
            cases = ",".join(str(c) for c in item.get("failed_cases", ())) or "n/a"
            score_info = ""
            if item.get("current_score") is not None and item.get("candidate_score") is not None:
                score_info = f"; score={item['current_score']}->{item['candidate_score']}"
            lines.append(
                f"[rejected v{item.get('skill_version', '?')}; reason={item.get('reason', '')}{score_info}; "
                f"cases={cases}] edits={item.get('edits_summary', '')}"
            )
        return "\n".join(lines)

    def _decision_artifact(self, event, field, directory):
        reference = event.get(field)
        if not isinstance(reference, str):
            return {}
        path = Path(reference)
        if path.parent != self.root / directory or path.suffix != ".json":
            return {}
        try:
            reject_symlinks(path)
            raw = path.read_text(encoding="utf-8")
            expected = event.get("proposal_hash" if field == "proposal_ref" else "validation_report_hash")
            if expected is not None and sha(raw) != expected:
                return {}
            result = json.loads(raw)
            if (result.get("event_id") == event["event_id"]
                    and result.get("attempt_id") == event.get("attempt_id")):
                return result
        except (OSError, AttributeError, ValueError, TypeError, KeyError) as error:
            self.auxiliary_errors.append("Unable to read decision artifact: " + type(error).__name__)
        return {}

    @staticmethod
    def _decision_excerpt(value, limit):
        if isinstance(value, str) and memory_content_allowed(value):
            return " ".join(value.split())[:limit]
        return ""

    def decision_history_prompt(self, target: SkillSnapshot, evidence: dict, limit: int = 4) -> str:
        """Project redacted SkillHone-style observations from this skill's audit history."""
        if limit <= 0:
            return ""
        key = sha(str(target.path) + "\0" + target.name)
        terminal = {"updated", "rejected", "deferred", "interrupted", "conflict", "discarded"}
        history = self._history_for(key)
        windows = {}
        for row in self._read_records(self.root / "evidence.jsonl"):
            if (row.get("target") or {}).get("path") == str(target.path):
                windows[(row.get("event_id"), row.get("attempt_id"))] = row.get("evidence", {})

        rejected = {row.get("event_id"): row for row in self._read_records(self.root / key / "rejected_edits.jsonl")}
        rows = {}
        seen = set()
        for event in reversed(history):
            event_id = event.get("event_id")
            attempt = (event_id, event.get("attempt_id"))
            status = event.get("status")
            if not event_id or status not in terminal or attempt in seen:
                continue
            seen.add(attempt)
            window = windows.get(attempt, {})
            proposal_record = self._decision_artifact(event, "proposal_ref", "proposals")
            proposal = proposal_record.get("proposal")
            proposal = proposal if isinstance(proposal, dict) else {}
            legacy = rejected.get(event_id, {})
            if not window and not proposal and not legacy and status != "updated":
                continue
            report = self._decision_artifact(event, "validation_report_ref", "validation")
            diagnosis = self._decision_excerpt(
                window.get("feedback") or proposal.get("reasoning") or window.get("user") or event.get("reason"), 100,
            )
            trace = window.get("trace_summary", {})
            failure_types = [
                self._decision_excerpt(error.get("name"), 30) + "/" + self._decision_excerpt(error.get("status"), 15)
                for error in trace.get("error_tools", ())[:5] if isinstance(error, dict)
            ] if isinstance(trace, dict) else []
            edits = proposal.get("edits")
            revision = ", ".join(
                self._decision_excerpt(edit.get("op"), 20) + " " +
                self._decision_excerpt(edit.get("content") or edit.get("target"), 45)
                for edit in edits[:4] if isinstance(edit, dict)
            ) if isinstance(edits, list) else self._decision_excerpt(proposal.get("action"), 20)
            if not revision:
                revision = self._decision_excerpt(legacy.get("edits_summary"), 100)
            metrics = {}
            for arm in ("old", "candidate"):
                scores = report.get(arm)
                if isinstance(scores, dict):
                    metrics[arm] = {metric: scores[metric] for metric in ("successes", "hard_failures")
                                    if type(scores.get(metric)) is int}
            if not metrics and legacy:
                metrics["legacy_scores"] = {
                    key: legacy[key] for key in ("current_score", "candidate_score")
                    if type(legacy.get(key)) in (int, float)
                }
            version = self._decision_excerpt(
                event.get("version") or (event.get("target") or {}).get("version") or legacy.get("skill_version"), 32,
            )
            if status == "deferred" and report.get("execution_failed"):
                outcome_reason = "validation_execution_error"
            elif report:
                category = report.get("reason")
                outcome_reason = category if category in {
                    "approved",
                    "no_validation_gain",
                    "hard_failure_regression",
                    "protected_regression",
                    "development_replay_failed",
                    "validation_execution_error",
                    "insufficient_attributed_evidence",
                    "invalid_protection_baseline",
                    "invalid_execution_baseline",
                    "invalid_required_repair_role",
                    "judge_compliance_inconsistent",
                    "judge_preference_inconsistent",
                    "judge_response_invalid",
                    "no_matching_validation_cases",
                    "no_affected_validation_cases",
                    "current_replay_not_approved",
                    "current_replay_baseline_already_passed",
                    "pending_draft_limit_exceeded",
                    "approved_case_drifted",
                    "validation_window_drifted",
                    "regression_window_drifted",
                    "scoring_config_drifted",
                    "baseline_drifted",
                } else "validation_result"
            else:
                outcome_reason = self._decision_excerpt(event.get("reason"), 100)
            row = {"event_id": self._decision_excerpt(event_id, 80), "version": version,
                   "diagnosis": diagnosis, "revision": revision, "evidence": metrics,
                   "failure_types": failure_types, "outcome": status, "reason": outcome_reason}
            rows[f"{len(rows):08d}"] = row
        query = " ".join(str(evidence.get(field, "")) for field in ("user", "feedback"))
        trace = evidence.get("trace_summary", {})
        if isinstance(trace, dict):
            query += " " + " ".join(str(item.get("name", "")) for item in trace.get("error_tools", ())
                                    if isinstance(item, dict))
        ranked = rank(query, [
            (key, " ".join((row["diagnosis"], row["revision"], row["reason"], *row["failure_types"])))
            for key, row in rows.items()
        ], len(rows))
        selected = ranked[:limit]
        if limit >= 2 and selected:
            first_status = rows[selected[0]]["outcome"]
            opposite = "rejected" if first_status == "updated" else "updated"
            peer = next((key for key in ranked if rows[key]["outcome"] == opposite), None)
            if peer is not None:
                selected = [selected[0], peer, *(key for key in selected[1:] if key != peer)][:limit]
            if first_status not in {"updated", "rejected"}:
                failed = next((key for key in ranked if rows[key]["outcome"] == "rejected"), None)
                if peer and failed:
                    selected = [peer, failed, *(key for key in selected if key not in {peer, failed})][:limit]
        lines = []
        remaining = 2048
        for key in selected:
            line = json.dumps(rows[key], ensure_ascii=False, separators=(",", ":"))
            size = len(line.encode("utf-8")) + 1
            if size > 1000:
                row = {**rows[key], "diagnosis": rows[key]["diagnosis"][:60], "revision": rows[key]["revision"][:75],
                       "failure_types": rows[key]["failure_types"][:2], "reason": rows[key]["reason"][:60]}
                line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                size = len(line.encode("utf-8")) + 1
            if size <= remaining:
                lines.append(line)
                remaining -= size
        return "\n".join(lines)

    def current_edit_budget(self, name: str) -> int:
        """根据 SkillOpt `LRScheduler` 计算指定技能当前步的文本学习率（允许最大编辑条数）。"""
        step = self._step_counts.get(name, 0) + 1
        return self.scheduler.get_lr(step)

    def _protected_focus(self, snap: SkillSnapshot) -> Counter:
        """Use the committed audit history as an independent protection list."""
        key = sha(str(snap.path) + "\0" + snap.name)
        protected = Counter(snap.focus_items)
        for root in (*self.legacy_roots, self.root):
            for event in self._read_records(root / key / "provenance.jsonl"):
                if event.get("status") in {"focus_baseline", "updated"}:
                    protected |= Counter(event.get("protected_focus", ()))
        return protected

    def _check_focus(self, snap, candidate):
        missing = self._protected_focus(snap) - Counter(candidate.focus_items)
        if missing:
            raise ValueError("SkillDiff [FOCUS] clause removed or altered: " + next(iter(missing))[:80])

    def apply(
        self,
        name: str,
        edits,
        event_id=None,
        base_hash=None,
        description=None,
        when_to_use=None,
        reason: str = "",
        permission_mode: str = "default",
        authorized: bool = False,
        max_edits: int | None = None,
        _prepare_only: bool = False,
        _validation: str = "unvalidated",
        _expected_resources=None,
        _expected_target=None,
    ):
        """应用 SkillOpt 有界编辑补丁（`append`/`insert_after`/`replace`/`delete`）更新技能。

        安全不变量:
            1. 权限门槛：`acceptEdits` / `bypassPermissions` 或显式 `authorized=True`；
            2. 编辑预算：由 `SkillOpt` `LRScheduler`（或 `max_edits`）限制单步编辑操作数；
            3. `base_hash` OCC 冲突检测与资源防漂移校验；
            4. SkillDiff 护栏适用于每个候选，包括通过评估的候选。
        """
        event_id = event_id or uuid.uuid4().hex
        with self._lock:
            if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
                return self._reject(name, event_id, "Permission required", record=False)
            completed = self._completed(name, event_id)
            if completed and not _prepare_only:
                return completed
            try:
                snap = self.skills.load(name)
                if _expected_target is not None and snap.identity() != _expected_target.identity():
                    raise ValueError("Pinned skill changed")
                if _expected_resources is not None and snap.resources != _expected_resources:
                    raise ValueError("Resource drift during validation")
                if base_hash != snap.content_hash:
                    raise ValueError("Base hash conflict")
                if not isinstance(edits, (list, tuple)) or not edits:
                    raise ValueError("At least one edit is required")
                budget = self.current_edit_budget(name)
                if max_edits is not None:
                    if type(max_edits) is not int or max_edits < 1:
                        raise ValueError("Invalid edit budget")
                    budget = min(budget, max_edits)
                if len(edits) > budget:
                    raise ValueError(f"Edit count {len(edits)} exceeds SkillOpt lr budget {budget}")
                normalized_edits = [_normalize_edit(e) for e in edits]
                if any(len(edit.target.encode("utf-8")) + len(edit.content.encode("utf-8"))
                       > self.max_edit_bytes for edit in normalized_edits):
                    raise ValueError(f"Edit exceeds {self.max_edit_bytes} UTF-8 bytes")
                body, reports = apply_patch_with_report(
                    snap.body, Patch(edits=normalized_edits, reasoning=reason)
                )
                if not any(r.get("status", "").startswith("applied_") for r in reports):
                    raise ValueError("No edit matched target or produced a change")
                candidate = self._prepare_update(snap, body, description, when_to_use)
                try:
                    self._check_focus(snap, candidate)
                except ValueError as error:
                    rejection = self._reject(name, event_id, str(error), record=False)
                    rejection["failure_kind"] = "focus_item_violation"
                    if not _prepare_only:
                        self._record(name, rejection)
                    self._save_rejected_edit(name, {
                        "event_id": event_id,
                        "reason": "focus_item_violation",
                        "edits_summary": json.dumps([e.to_dict() for e in normalized_edits], ensure_ascii=False)[:800],
                        "skill_version": snap.version,
                    })
                    return rejection
                res = candidate if _prepare_only else self._commit(
                    snap, candidate, event_id, reason, _validation,
                )
                if not _prepare_only and isinstance(res, dict) and res.get("status") == "updated":
                    self._step_counts[name] = self._step_counts.get(name, 0) + 1
                    res["edit_reports"] = reports
                return res
            except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
                return self._reject(name, event_id, str(error), record=not _prepare_only)

    def apply_learned_edits(
        self,
        name: str,
        edit_records: Sequence[EditRecord | dict],
        *,
        event_id=None,
        base_hash=None,
        reason: str = "",
        permission_mode: str = "default",
        authorized: bool = False,
        _validation: str = "unvalidated",
    ):
        """使用 `SkillOpt-Sleep` (`skillopt_vendor/memory.py`) 维护受保护的 `LEARNED` 区块而不触碰手写正文。"""
        event_id = event_id or uuid.uuid4().hex
        with self._lock:
            if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
                return self._reject(name, event_id, "Permission required", record=False)
            try:
                snap = self.skills.load(name)
                if base_hash is not None and base_hash != snap.content_hash:
                    raise ValueError("Base hash conflict")
                records = [
                    r if isinstance(r, EditRecord) else EditRecord(**r)
                    for r in edit_records
                ]
                new_body, applied, unmatched = apply_edits_detailed(snap.body, records)
                if not applied:
                    raise ValueError("No learned edit applied")
                res = self._publish(
                    snap,
                    new_body,
                    event_id,
                    None,
                    None,
                    reason or "skillopt_sleep_learned_update",
                    False,
                    _validation,
                )
                if isinstance(res, dict):
                    res["applied_learned"] = len(applied)
                    res["unmatched_learned"] = len(unmatched)
                return res
            except (ValueError, KeyError, TypeError, OSError) as error:
                return self._reject(name, event_id, str(error))

    def _annotation_candidate(self, snap, coverage):
        original = snap.raw.decode("utf-8")
        marked = mark_new_items(original, coverage)
        if marked == original:
            return None
        front, body = split_document(marked)
        version = self._next_version(snap.version)
        if not front:
            return self._prepare(snap, body, version, snap.description, snap.when_to_use)
        matches = list(re.finditer(r"(?m)^([ \t]*version[ \t]*:[ \t]*)[^\r\n]*", front))
        if matches:
            effective = matches[-1]
            front = front[:effective.end(1)] + version + front[effective.end():]
        else:
            newline = "\r\n" if front.startswith("---\r\n") else "\n"
            pos = len("---" + newline)
            front = front[:pos] + "version: " + version + newline + front[pos:]
        raw = (front + body).encode("utf-8")
        normalized = _snapshot_text(raw)
        metadata, parsed_body = parse_markdown(normalized)
        return replace(snap, version=version, body=parsed_body, metadata=MappingProxyType(metadata),
                       raw=raw, content_hash=hashlib.sha256(raw).hexdigest(),
                       focus_items=extract_focus_items(normalized))

    def annotate_skilldiff(
        self, name: str, coverage: dict[str, int], *, event_id=None,
        permission_mode: str = "default", authorized: bool = False,
    ):
        """Import human-approved coverage through the existing manual annotation entry point."""
        event_id = event_id or uuid.uuid4().hex
        with self._lock:
            if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
                return self._reject(name, event_id, "Permission required", record=False)
            try:
                snap = self.skills.load(name)
                candidate = self._annotation_candidate(snap, coverage)
                if candidate is None:
                    return {"status": "unchanged", "event_id": event_id, "content_hash": snap.content_hash}
                return self._commit(snap, candidate, event_id, "skilldiff_focus_annotation", "skilldiff")
            except (ValueError, KeyError, TypeError, OSError) as error:
                return self._reject(name, event_id, str(error))

    async def validate_annotation(self, target, coverage, gate, *, context=None, plan=None, development_plan=None):
        """Evaluate an explicit offline annotation under the same publication gate."""
        event_id = uuid.uuid4().hex
        decision = {
            "event_id": event_id,
            "attempt_id": event_id,
            "target": target.identity(),
            "skill_path": str(target.path),
            "evolution_mode": "optimization",
        }
        reason = "skilldiff_focus_annotation"
        try:
            if not isinstance(gate, SkillValidationGate) or not gate.is_scoped:
                outcome = {
                    **decision,
                    "status": "rejected",
                    "reason": "Validated annotation requires a scoped SkillValidationGate",
                }
                self._record(target.name, outcome)
                return outcome
            if self.skills.load(target.name).identity() != target.identity():
                raise ValueError("Pinned skill changed")
            frozen_plan = plan
            if frozen_plan is None:
                if development_plan is not None:
                    raise ValueError("Development window requires a matching validation window")
                window = gate.freeze_manifest()
                frozen_plan = gate.resolve_plan(target.name, window=window)
                development = gate.resolve_plan(
                    target.name, splits=("development",), window=window, allow_empty=True
                )
                development_plan = development if development.cases else None
            else:
                gate.verify_window_origin(
                    target.name, frozen_plan, development_plan, require_live_match=True
                )
            self._bind_plan_metadata(decision, frozen_plan, gate, development_plan)
            blocked = frozen_plan.reason or (development_plan.reason if development_plan else "")
            if blocked:
                outcome = {**decision, "status": "deferred", "reason": blocked}
                self._record(target.name, outcome)
                return outcome
            if development_plan is not None and self._has_unfinalized_approval(development_plan):
                outcome = {**decision, "status": "deferred", "reason": "approval_not_finalized"}
                self._record(target.name, outcome)
                return outcome
            candidate = self._annotation_candidate(target, coverage)
            if candidate is None:
                return {"status": "unchanged", "event_id": event_id, "content_hash": target.content_hash}
            self._check_focus(target, candidate)
            self._save_proposal(decision, {"action": "annotate", "name": target.name, "reasoning": reason,
                                           "coverage": coverage})
            report = await self._run_gate(
                gate, target, candidate, decision, context, plan=frozen_plan, development_plan=development_plan,
            )
            if report.get("approved"):
                result = self._commit(
                    target, candidate, event_id, reason, "validated",
                    decision=decision, report=report, plan=frozen_plan, development_plan=development_plan, gate=gate,
                )
                if result.get("status") == "updated":
                    record_pub = getattr(gate, "record_published", None)
                    if callable(record_pub):
                        record_pub(candidate, report)
                return result
            status = "deferred" if (report.get("execution_failed") or report.get("deferred")) else "rejected"
            reason = report.get("reason", "Validation rejected annotation")
        except asyncio.CancelledError:
            self._record(target.name, {**decision, "status": "interrupted", "reason": "Annotation cancelled"})
            raise
        except BudgetExceeded:
            status, reason = "deferred", "Annotation validation budget exhausted"
        except _DeferredPublicationError as error:
            status, reason = "deferred", str(error)
        except (ValueError, KeyError, OSError, RuntimeError) as error:
            status, reason = "conflict", str(error)
        outcome = {**decision, "status": status, "reason": reason}
        self._record(target.name, outcome)
        return outcome

    @staticmethod
    def _next_version(version: str) -> str:
        parts = version.split(".")
        if len(parts) != 3 or not all(x.isascii() and x.isdigit() for x in parts):
            raise ValueError("Invalid semantic version")
        return ".".join(parts[:2] + [str(int(parts[2]) + 1)])

    def _prepare_update(self, snap, body, description=None, when_to_use=None):
        description = snap.description if description is None else description
        when_to_use = snap.when_to_use if when_to_use is None else when_to_use
        if (body, description, when_to_use) == (snap.body, snap.description, snap.when_to_use):
            raise ValueError("No effective change")
        return self._prepare(snap, body, self._next_version(snap.version), description, when_to_use)


    @staticmethod
    def _prepare(snap, body, version, description, when_to_use):
        if not isinstance(body, str) or not body.strip() or any(line.strip() == "---" for line in body.splitlines()):
            raise ValueError("Invalid body/frontmatter delimiter")
        if not isinstance(description, str) or len(description) > 1024:
            raise ValueError("Invalid description")
        if not isinstance(when_to_use, str) or len(when_to_use) > 500:
            raise ValueError("Invalid when_to_use")
        metadata = {
            **{key: value for key, value in snap.metadata.items() if key != "__null_baseline__"},
            "name": snap.name, "version": version, "description": description, "when_to_use": when_to_use,
        }
        raw = ("---\n" + "\n".join(k + ": " + json.dumps(v, ensure_ascii=False) for k, v in metadata.items())
               + "\n---\n" + body).encode("utf-8")
        return replace(snap, body=body, version=version, description=description, when_to_use=when_to_use,
                       metadata=MappingProxyType(metadata), raw=raw, content_hash=hashlib.sha256(raw).hexdigest(),
                       focus_items=extract_focus_items(raw.decode("utf-8")))

    def _publish(self, snap, body, event_id, description=None, when_to_use=None, reason="",
                 prepare_only=False, validation="unvalidated"):
        candidate = self._prepare_update(snap, body, description, when_to_use)
        self._check_focus(snap, candidate)
        return candidate if prepare_only else self._commit(snap, candidate, event_id, reason, validation)

    def _archive_path(self, key: str, version: str) -> Path:
        for root in (self.root, *reversed(self.legacy_roots)):
            path = root / key / (version + ".md")
            reject_symlinks(path)
            if path.exists():
                return path
        return self.root / key / (version + ".md")

    @staticmethod
    def _archive_reference(history: list[dict], version: str) -> tuple[str, bool] | None:
        for event in history:
            if event.get("status") == "updated" and event.get("version") == version:
                expected = event.get("snapshot_hash") or event.get("content_hash")
                if isinstance(expected, str):
                    return expected, bool(event.get("byte_hash"))
        for event in history:
            base_path = event.get("base_snapshot_path")
            expected = event.get("base_hash")
            if (event.get("status") in {"prepared", "updated"} and isinstance(base_path, str)
                    and Path(base_path).name == version + ".md" and isinstance(expected, str)):
                return expected, bool(event.get("byte_hash"))
        return None

    @staticmethod
    def _write_archive(path: Path, raw: bytes) -> None:
        reject_symlinks(path)
        if path.exists():
            if path.read_bytes() != raw:
                raise ValueError("Skill archive already contains different bytes")
        else:
            atomic(path, raw, exclusive=True)

    def _archive_baseline(self, folder: Path, baseline: SkillSnapshot, history: list[dict]) -> Path:
        path = self._archive_path(folder.name, baseline.version)
        reference = self._archive_reference(history, baseline.version)
        if ((path.exists() and path.read_bytes() != baseline.raw)
                or (reference and _snapshot_digest(baseline.raw, reference[1]) != reference[0])):
            path = folder / (baseline.version + "-" + baseline.content_hash + ".md")
        self._write_archive(path, baseline.raw)
        return path

    def _commit(
        self, baseline, candidate, event_id, reason, validation, *,
        decision=None, report=None, plan=None, development_plan=None,
        required_repair_case_ids: Sequence[str] = (), gate=None,
        mode: EvolutionMode = "optimization",
    ):
        """Commit the already prepared and, for automated edits, evaluated bytes."""
        name, path = candidate.name, candidate.path
        new = baseline.metadata.get("__null_baseline__") is True
        approval_lock = (
            self.drafts.approval_lock(gate.manifest_path)
            if isinstance(gate, SkillValidationGate) and (report is not None or validation == "validated")
            else nullcontext()
        )
        with self._lock, file_lock(self.root / ".publish.lock"), approval_lock:
            history = self._history_for(sha(str(path) + "\0" + name), reconcile=True)
            reject_symlinks(path)
            live = self.skills.capture_catalog().get(name)
            completed = next((
                entry for entry in reversed(history)
                if entry.get("event_id") == event_id and entry.get("status") == "updated"
            ), None)
            if completed is not None:
                if completed.get("content_hash") == candidate.content_hash:
                    return completed
                raise ValueError("Maintenance event has already published a different candidate")
            if self._pending_publications(history):
                raise ValueError("A previous skill publication could not be reconciled")
            if new:
                if live is not None or path.exists() or (path.parent.is_dir() and any(path.parent.iterdir())):
                    raise ValueError("Skill or its resources already exist")
            elif live is None or baseline.identity() != live.identity():
                raise ValueError("Pinned skill or resources changed")
            if hashlib.sha256(candidate.raw).hexdigest() != candidate.content_hash:
                raise ValueError("Candidate bytes do not match their digest")
            if candidate.path != baseline.path or candidate.resources != baseline.resources:
                raise ValueError("Candidate identity or resources changed")
            if report is not None or validation == "validated":
                if report is None:
                    raise ValueError("Validated publication requires an evaluation report")
                if plan is None or not isinstance(gate, SkillValidationGate) or not gate.is_scoped:
                    raise ValueError("Validated publication requires a frozen skill-level validation window")
                if decision is None:
                    raise ValueError("Validated publication requires a recorded decision")
                self._check_report(
                    report, baseline, candidate, decision,
                    plan=plan, development_plan=development_plan,
                    required_repair_case_ids=required_repair_case_ids, gate=gate,
                    mode=mode,
                )
                self._reverify_live_replay_approval(
                    name, decision, gate, plan, development_plan, required_repair_case_ids,
                    mode=mode,
                )
                if (report.get("event_id") != event_id
                        or report.get("proposal_hash") != decision.get("proposal_hash")
                        or decision.get("window_hash") != plan.version
                        or report != self._decision_artifact(decision, "validation_report_ref", "validation")
                        or not self._decision_artifact(decision, "proposal_ref", "proposals")):
                    raise ValueError("Validation report belongs to a different proposal")
            if not new:
                self._check_focus(live, candidate)
            for relative in candidate.resources:
                read_skill_resource(candidate, relative)
            folder = self._dir(name, str(path))
            existing_archive = self._archive_path(folder.name, candidate.version)
            reference = self._archive_reference(history, candidate.version)
            if ((existing_archive.exists() and existing_archive.read_bytes() != candidate.raw)
                    or (reference and _snapshot_digest(candidate.raw, reference[1]) != reference[0])):
                raise ValueError("Candidate version is already archived with different contents")
            snapshot_path = folder / (candidate.version + ".md")
            event = {
                **(decision or {}),
                "status": "prepared", "validation": validation, "name": name, "event_id": event_id,
                "version": candidate.version, "base_hash": None if new else baseline.content_hash,
                "snapshot_path": str(snapshot_path), "snapshot_hash": candidate.content_hash,
                "skill_path": str(path), "content_hash": candidate.content_hash, "reason": reason,
                "byte_hash": True, "protected_focus": list(candidate.focus_items),
                "resources": dict(candidate.resources),
            }
            if not new:
                base_path = self._archive_baseline(folder, baseline, history)
                event["base_snapshot_path"] = str(base_path)
            self._record(name, event)
            if not new:
                if self.skills.load(name).identity() != baseline.identity() or path.read_bytes() != baseline.raw:
                    raise ValueError("Concurrent modification")
            atomic(path, candidate.raw, exclusive=new)
            result = {**event, "status": "updated", "auxiliary_errors": []}
            try:
                self._write_archive(snapshot_path, candidate.raw)
                self._record(name, result)
            except Exception as error:
                result["auxiliary_errors"].append(str(error))
            return result

    def rollback(self, name: str, version: str, event_id=None, permission_mode: str = "default", authorized: bool = False):
        """基于历史归档快照将技能安全回滚至指定版本并递增 SemVer 补丁号。"""
        event_id = event_id or uuid.uuid4().hex
        with self._lock:
            if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
                return self._reject(name, event_id, "Permission required", record=False)
            completed = self._completed(name, event_id)
            if completed:
                return completed
            try:
                if not version or any(c not in "0123456789." for c in version):
                    raise ValueError("Invalid version")
                baseline = self.skills.load(name)
                key = sha(str(baseline.path) + "\0" + name)
                raw = self._archive_path(key, version).read_bytes()
                reference = self._archive_reference(self._history_for(key), version)
                if reference and _snapshot_digest(raw, reference[1]) != reference[0]:
                    raise ValueError("Rollback snapshot does not match its recorded digest")
                metadata, body = parse_markdown(_snapshot_text(raw))
                return self._publish(
                    baseline,
                    body,
                    event_id,
                    metadata.get("description", ""),
                    metadata.get("when_to_use", ""),
                    "rollback " + version,
                )
            except (ValueError, KeyError, OSError, RuntimeError) as error:
                return self._reject(name, event_id, str(error))

    def discard(self, name: str, event_id=None, reason: str = "") -> dict:
        """显式丢弃无依据或放弃的演化提议并写入审计轨迹。"""
        result = {"status": "discarded", "event_id": event_id or uuid.uuid4().hex, "reason": reason}
        try:
            self._record(name, result)
        except Exception as error:
            result["auxiliary_errors"] = [str(error)]
        return result

    def _null_baseline(self, name):
        if not is_skill_name(name):
            raise ValueError("Invalid new skill name")
        path = self.skills.project_skills / name / "SKILL.md"
        reject_symlinks(path)
        return SkillSnapshot(
            name=name, path=path, version="0.0.0", description="", when_to_use="", body="",
            content_hash=sha(""), resources=MappingProxyType({}),
            metadata=MappingProxyType({"__null_baseline__": True}),
        )

    def create(
        self, name: str, body: str, description: str = "", when_to_use: str = "",
        permission_mode: str = "default", authorized: bool = False, event_id=None,
        _validation: str = "unvalidated",
    ):
        """Create a skill through the existing explicitly authorized store entry point."""
        event_id = event_id or uuid.uuid4().hex
        if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
            return self._reject(name, event_id, "Permission required", record=False)
        try:
            baseline = self._null_baseline(name)
            completed = self._completed(name, event_id)
            if completed:
                return completed
            candidate = self._prepare(baseline, body, "1.0.0", description, when_to_use)
            return self._commit(baseline, candidate, event_id, "", _validation)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
            return self._reject(name, event_id, str(error))

    def resolve_maintenance(self, evidence, catalog=None) -> SkillResolution:
        """Resolve maintenance from host evidence, then check used snapshots for drift."""
        catalog = self.skills.capture_catalog() if catalog is None else catalog
        query = " ".join(str(evidence.get(field, "")) for field in ("user", "feedback"))
        used = evidence.get("used_skill_ids", ())
        if not isinstance(used, (list, tuple)) or any(not isinstance(name, str) for name in used):
            return SkillResolution(None, (), "stale_target", "used_ids")
        resolved = self.skills.resolve_target(query, evidence.get("skill_id"), used, catalog)
        if resolved.target is not None and resolved.source == "used_ids" and "used_skill_snapshots" in evidence:
            if resolved.target.identity() not in evidence["used_skill_snapshots"]:
                return SkillResolution(None, resolved.candidates, "stale_target", resolved.source)
        return resolved

    def _bind_new_skill(self, event_id, target):
        path = self.root / "evidence.jsonl"
        reject_symlinks(path)
        with file_lock(self.root / ".evidence.lock"):
            prior = next((row["creation_target"] for row in self._read_records(path)
                          if row.get("event_id") == event_id and "creation_target" in row), None)
            if prior is None:
                self._append_record(path, {"event_id": event_id, "creation_target": target.identity()})
            elif prior != target.identity():
                raise ValueError("Maintenance event already identifies a different new skill")

    async def maintain(
        self, window, model_call, permission_mode: str = "default", authorized: bool = False,
        event_id=None, evidence=None, target_snapshot=None, validation_gate=None,
        resolution=None, run_context=None, *, session_feedback: bool = False,
        mode: EvolutionMode | None = None,
    ):
        """Freeze a maintenance decision, evaluate or stage the candidate, and audit its outcome."""
        event_id = event_id or uuid.uuid4().hex
        attempt_id = uuid.uuid4().hex
        frozen_window = replay_audit_window(json.loads(json.dumps(window, ensure_ascii=False)))
        frozen_evidence = json.loads(json.dumps(evidence if evidence is not None else window, ensure_ascii=False))
        decision = {"event_id": event_id, "attempt_id": attempt_id}
        name = "_maintenance"

        def finish(status, reason, **extra):
            event = {**decision, "name": name, "status": status, "reason": reason,
                     **{key: value for key, value in extra.items() if key != "validation_report"}}
            result = {**event, **extra}
            try:
                self._record(name, event)
            except (OSError, RuntimeError, ValueError) as error:
                result["auxiliary_errors"] = [str(error)]
            return result

        if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
            return finish("rejected", "Permission required")
        if mode is not None and mode not in _VALID_MODES:
            return finish("rejected", f"Unknown evolution mode: {mode!r}")
        if validation_gate is not None and (
            not isinstance(validation_gate, SkillValidationGate) or not validation_gate.is_scoped
        ):
            return finish(
                "rejected",
                "Automated maintenance requires a scoped SkillValidationGate",
            )

        try:
            catalog = self.skills.capture_catalog()
            resolved = self.resolve_maintenance(frozen_evidence, catalog)
            target = target_snapshot if target_snapshot is not None else resolved.target
            if target is not None:
                name = target.name
                decision["target"] = target.identity()
                decision["skill_path"] = str(target.path)
            source_record = {
                **decision, "evidence": replay_audit_window(frozen_evidence),
                "resolution": resolution or {"source": resolved.source, "reason": resolved.reason,
                                             "candidates": [item.name for item in resolved.candidates]},
            }
            evidence_path = self.root / "evidence.jsonl"
            reject_symlinks(evidence_path)
            with file_lock(self.root / ".evidence.lock"):
                event_records = [row for row in self._read_records(evidence_path) if row.get("event_id") == event_id]
                existing = next((row for row in event_records if "evidence" in row), None)
                if existing is not None:
                    if replay_audit_window(existing["evidence"]) != source_record["evidence"]:
                        return finish("conflict", "Maintenance event already identifies different inputs")
                    created = next((row["creation_target"] for row in event_records if "creation_target" in row), None)
                    if created:
                        key = sha(created["path"] + "\0" + created["name"])
                        completed = self._completed_for(key, event_id)
                        if completed:
                            return completed
                    existing_target = existing.get("target") or {}
                    resolved_target = source_record.get("target") or {}
                    if resolved.source == "used_ids" and resolved.reason == "stale_target" and len(resolved.candidates) == 1:
                        current = resolved.candidates[0]
                        if (existing_target.get("path") == str(current.path)
                                and existing_target.get("name") == current.name
                                and (target_snapshot is None or resolved_target == existing_target)):
                            key = sha(str(current.path) + "\0" + current.name)
                            completed = self._completed_for(key, event_id)
                            if completed and completed.get("base_hash") == existing_target.get("content_hash"):
                                return completed
                    if existing_target.get("path") != resolved_target.get("path"):
                        return finish("conflict", "Maintenance event already identifies different inputs")
                    if existing_target != resolved_target:
                        completed = self._completed(name, event_id)
                        if completed and completed.get("base_hash") == existing_target.get("content_hash"):
                            return completed
                        return finish("conflict", "Maintenance event already identifies a different skill version")
                self._append_record(evidence_path, source_record)

            if (resolution or {}).get("reason") in {"ambiguous", "stale_target"}:
                return finish("deferred", resolution["reason"])
            if resolved.reason == "stale_target" or (
                resolved.reason == "ambiguous" and (target_snapshot is None or resolved.source == "used_ids")
            ):
                return finish("deferred", resolved.reason)
            if target is not None:
                completed = self._completed(name, event_id)
                if completed:
                    return completed
                if (catalog.get(name) is None or catalog[name].identity() != target.identity()
                        or (resolved.source in {"explicit_id", "used_ids"} and resolved.target != target)):
                    return finish("conflict", "Pinned skill changed")
                with self._lock, file_lock(self.root / ".publish.lock"):
                    if target.focus_items and not any(
                        event.get("status") in {"focus_baseline", "updated"} and "protected_focus" in event
                        for event in self.history(name)
                    ):
                        self._record(name, {"status": "focus_baseline", "skill_path": str(target.path),
                                            "event_id": event_id, "protected_focus": list(target.focus_items)})
            edit_budget = self.current_edit_budget(name) if target is not None else 1
            frozen_plan = None
            source_plan = None
            development_plan = None
            manifest_window = None
            allowed_new_names: list[str] | None = None
            scoped_gate = validation_gate is not None
            requires_replay_approval = bool(
                session_feedback
                or frozen_evidence.get("feedback_source") == "session_followup"
                or ("replay" in frozen_evidence and frozen_evidence.get("feedback"))
            )
            effective_mode: EvolutionMode = (
                mode if mode is not None else ("maintenance" if requires_replay_approval else "optimization")
            )
            if effective_mode == "maintenance":
                requires_replay_approval = True
            decision["evolution_mode"] = effective_mode
            exclude_turn_id = frozen_evidence.get("turn_id")
            if not exclude_turn_id and isinstance(frozen_evidence.get("replay"), dict):
                exclude_turn_id = frozen_evidence["replay"].get("turn_id")
            exclude_fp = None
            if isinstance(frozen_evidence.get("user"), str) and frozen_evidence["user"].strip():
                replay_files = {}
                if isinstance(frozen_evidence.get("replay"), dict):
                    replay_files = {
                        p: t
                        for p, t in frozen_evidence["replay"].get("files", {}).items()
                        if t is not None
                    }
                exclude_fp = _task_fingerprint({"prompt": frozen_evidence["user"], "files": replay_files})
            decision["exclude_turn_id"] = exclude_turn_id
            decision["exclude_task_fingerprint"] = exclude_fp
            if scoped_gate:
                manifest_window = validation_gate.freeze_manifest()
                if manifest_window.reason:
                    return finish("deferred", manifest_window.reason)
                if target is not None:
                    frozen_plan = validation_gate.resolve_plan(
                        target.name,
                        splits=("validation",),
                        window=manifest_window,
                        exclude_turn_id=exclude_turn_id,
                        exclude_task_fingerprint=exclude_fp,
                        allow_empty=(effective_mode == "maintenance"),
                        require_affected=(effective_mode == "optimization"),
                    )
                    if frozen_plan.reason:
                        return finish("deferred", frozen_plan.reason)
                    dev_candidate = validation_gate.resolve_plan(
                        target.name, splits=("development",), window=manifest_window, allow_empty=True,
                    )
                    if dev_candidate.reason:
                        return finish("deferred", dev_candidate.reason)
                    if dev_candidate.cases:
                        if self._has_unfinalized_approval(dev_candidate):
                            return finish("deferred", "approval_not_finalized")
                        development_plan = dev_candidate
                    self._bind_plan_metadata(decision, frozen_plan, validation_gate, development_plan)
                elif effective_mode == "optimization":
                    source_plan = validation_gate.resolve_plan(
                        None,
                        splits=("validation",),
                        window=manifest_window,
                        exclude_turn_id=exclude_turn_id,
                        exclude_task_fingerprint=exclude_fp,
                    )
                    allowed_new_names = sorted({
                        case["skill_id"]
                        for case in source_plan.cases
                        if case["skill_id"] not in catalog
                        and case["role"] == "affected"
                        and case["split"] == "validation"
                    })
                    if source_plan.reason or not allowed_new_names:
                        return finish("deferred", source_plan.reason or "no_matching_validation_cases")
            decision["edit_budget"] = edit_budget
            frozen_window["_maintenance"] = {
                "target": target,
                "edit_budget": edit_budget,
                "catalog": catalog,
                **({"allowed_new_skill_names": allowed_new_names} if allowed_new_names is not None else {}),
            }
            proposed = await model_call(frozen_window) or {"action": "discard"}
            self._save_proposal(decision, proposed)
            if not isinstance(proposed, dict):
                return finish("rejected", "Invalid model proposal")
            action = proposed.get("action", "apply")
            reason = proposed.get("reasoning", proposed.get("reason", ""))
            reason = reason if isinstance(reason, str) else ""
            if action == "discard":
                return finish("discarded", reason)
            proposed_name = proposed.get("name")
            if not is_skill_name(proposed_name):
                return finish("rejected", "A valid skill name is required")

            if action == "apply":
                if target is None or proposed_name != target.name:
                    return finish("rejected", "Proposal does not match a pinned skill")
            elif action == "create":
                if target is not None or resolved.candidates or proposed_name in catalog:
                    return finish("rejected", "Create requires a new skill")
                if scoped_gate:
                    if source_plan is not None:
                        frozen_plan = validation_gate.resolve_plan(
                            proposed_name, splits=("validation",), window=source_plan
                        )
                    else:
                        frozen_plan = validation_gate.resolve_plan(
                            proposed_name,
                            splits=("validation",),
                            window=manifest_window,
                            exclude_turn_id=exclude_turn_id,
                            exclude_task_fingerprint=exclude_fp,
                            allow_empty=True,
                            require_affected=False,
                        )
                    if frozen_plan.reason:
                        return finish("deferred", frozen_plan.reason)
                    development = validation_gate.resolve_plan(
                        proposed_name, splits=("development",), window=manifest_window, allow_empty=True,
                    )
                    if development.reason:
                        return finish("deferred", development.reason)
                    if development.cases:
                        if self._has_unfinalized_approval(development):
                            return finish("deferred", "approval_not_finalized")
                        development_plan = development
                    self._bind_plan_metadata(decision, frozen_plan, validation_gate, development_plan)
                name = proposed_name
                target = self._null_baseline(name)
                decision["skill_path"] = str(target.path)
                self._bind_new_skill(event_id, target)
            else:
                return finish("rejected", "Unknown maintenance action")

            async with self._async_locks.setdefault(name, asyncio.Lock()):
                completed = self._completed(name, event_id)
                if completed:
                    return completed
                if action == "apply":
                    candidate = self.apply(
                        name, proposed.get("edits"), event_id=event_id, base_hash=target.content_hash,
                        description=proposed.get("description"), when_to_use=proposed.get("when_to_use"),
                        reason=reason, permission_mode=permission_mode, authorized=authorized,
                        max_edits=edit_budget, _prepare_only=True, _expected_target=target,
                    )
                    if isinstance(candidate, dict):
                        return finish("rejected", candidate["reason"], failure_kind=candidate.get("failure_kind"))
                    if Counter(candidate.focus_items) - Counter(target.focus_items):
                        return finish("rejected", "Only explicit expert annotation can add FOCUS clauses")
                else:
                    candidate = self._prepare(target, proposed.get("body"), "1.0.0",
                                              proposed.get("description", ""), proposed.get("when_to_use", ""))
                    if candidate.focus_items:
                        return finish("rejected", "Only explicit expert annotation can add FOCUS clauses")
                if validation_gate is None:
                    return finish("deferred", "Automated maintenance requires a scoped SkillValidationGate")

                if requires_replay_approval:
                    draft = build_replay_draft(
                        self.skills.root, frozen_evidence, skill_id=name,
                        session_id=getattr(self.session, "session_id", None), fallback_turn_id=event_id,
                    )
                    staged_path = self._stage_candidate(event_id, attempt_id, candidate)
                    prepared_meta = {
                        "event_id": event_id,
                        "attempt_id": attempt_id,
                        "evolution_mode": effective_mode,
                        "action": action,
                        "name": name,
                        "reason": reason,
                        "edit_budget": edit_budget,
                        "proposal_ref": decision["proposal_ref"],
                        "proposal_hash": decision["proposal_hash"],
                        "candidate_path": str(staged_path),
                        "candidate_bytes_hash": candidate.content_hash,
                        "baseline_identity": target.identity(),
                        "candidate_identity": candidate.identity(),
                        "is_create": action == "create",
                        "source_turn_id": draft["source_turn_id"],
                        "input_fingerprint": draft["input_fingerprint"],
                        "exclude_turn_id": exclude_turn_id,
                        "exclude_task_fingerprint": exclude_fp,
                        "window_hash": decision["window_hash"],
                        "ordered_case_ids": list(decision.get("ordered_case_ids", ())),
                        "metric_config": dict(decision.get("metric_config", {})),
                        "executor_version": EXECUTOR_VERSION,
                        "scoring_version": SCORING_VERSION,
                    }
                    staged_event = None

                    def record_staging(record):
                        nonlocal staged_event
                        staged_event = {
                            **decision,
                            "name": name,
                            "status": "deferred",
                            "reason": "current_replay_not_approved",
                            "replay_draft_id": record["id"],
                            "candidate_hash": candidate.content_hash,
                            "reused_existing_draft": False,
                        }
                        self._record(name, staged_event)

                    try:
                        _, _, saved_draft = self.drafts.save_or_reuse(
                            draft, prepared_candidate=prepared_meta, before_attach=record_staging,
                        )
                    except ValueError as err:
                        staged_path.unlink(missing_ok=True)
                        if staged_event is not None:
                            raise
                        return finish("deferred", "pending_draft_limit_exceeded", detail=str(err))
                    except (OSError, RuntimeError):
                        staged_path.unlink(missing_ok=True)
                        raise
                    if staged_event is not None:
                        return staged_event
                    staged_path.unlink(missing_ok=True)
                    effective_prepared = saved_draft.get("prepared_candidate")
                    if (saved_draft.get("review") or {}).get("status") != "pending" or not effective_prepared:
                        return finish("deferred", "replay_draft_not_pending", replay_draft_id=saved_draft["id"])
                    return finish(
                        "deferred",
                        "current_replay_not_approved",
                        replay_draft_id=saved_draft["id"],
                        candidate_hash=effective_prepared.get("candidate_bytes_hash", candidate.content_hash),
                        reused_existing_draft=True,
                    )

                scores = await self._run_gate(
                    validation_gate, target, candidate, decision, run_context,
                    plan=frozen_plan, development_plan=development_plan,
                    mode=effective_mode,
                )
                result_refs = {"validation_report": scores}
                if not scores.get("approved"):
                    reason_rej = scores.get("reason", "Validation gate rejected candidate")
                    if scores.get("execution_failed") or scores.get("deferred"):
                        return finish("deferred", reason_rej, **result_refs)
                    if action == "apply":
                        self._save_rejected_edit(name, {
                            "event_id": event_id, "reason": reason_rej, "gate_action": scores.get("gate_action", "reject"),
                            "current_score": scores.get("old", {}).get("score"),
                            "candidate_score": scores.get("candidate", {}).get("score"),
                            "edits_summary": json.dumps(proposed.get("edits", []), ensure_ascii=False)[:800],
                            "skill_version": target.version,
                        })
                    return finish("rejected", reason_rej, **result_refs)
                result = self._commit(
                    target, candidate, event_id, reason, "validated",
                    decision=decision, report=scores, plan=frozen_plan, development_plan=development_plan,
                    gate=validation_gate, mode=effective_mode,
                )
                if result.get("status") == "updated":
                    record_pub = getattr(validation_gate, "record_published", None)
                    if callable(record_pub):
                        record_pub(candidate, scores)
                if action == "apply":
                    self._step_counts[name] = self._step_counts.get(name, 0) + 1
                return {**result, **result_refs}
        except asyncio.CancelledError:
            finish("interrupted", "Maintenance cancelled")
            raise
        except BudgetExceeded:
            return finish("deferred", "Maintenance budget exhausted")
        except _DeferredPublicationError as error:
            return finish("deferred", str(error))
        except ValueError as error:
            return finish("conflict" if "validation_report_ref" in decision else "rejected", str(error))
        except Exception as error:
            return finish("deferred", "Maintenance execution failed: " + type(error).__name__)

    def _stage_candidate(self, event_id: str, attempt_id: str, candidate: SkillSnapshot) -> Path:
        path = self.root / "candidates" / (sha(str(event_id)) + "-" + attempt_id + ".md")
        reject_symlinks(path)
        atomic(path, candidate.raw)
        return path

    def _load_staged_candidate(self, baseline: SkillSnapshot, prepared: dict) -> SkillSnapshot:
        path = Path(str(prepared.get("candidate_path", "")))
        if path.parent != self.root / "candidates" or path.suffix != ".md":
            raise ValueError("Prepared candidate path is outside candidate store")
        reject_symlinks(path)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != prepared.get("candidate_bytes_hash"):
            raise ValueError("Prepared candidate bytes do not match recorded digest")
        normalized = _snapshot_text(raw)
        metadata, body = parse_markdown(normalized)
        candidate = replace(
            baseline,
            version=str(metadata.get("version", baseline.version)),
            description=str(metadata.get("description", baseline.description)),
            when_to_use=str(metadata.get("when_to_use", baseline.when_to_use)),
            body=body,
            metadata=MappingProxyType(metadata),
            raw=raw,
            content_hash=digest,
            focus_items=extract_focus_items(normalized),
        )
        if candidate.identity() != prepared.get("candidate_identity"):
            raise ValueError("Prepared candidate identity does not match recorded metadata")
        return candidate

    async def resume_draft(
        self,
        draft_id: str,
        validation_gate,
        *,
        permission_mode: str = "default",
        authorized: bool = False,
        run_context=None,
    ) -> dict:
        """Resume validation & publication of an approved replay draft with zero optimizer calls."""
        attempt_id = uuid.uuid4().hex
        if permission_mode not in ("acceptEdits", "bypassPermissions") and not authorized:
            return {"status": "rejected", "reason": "Permission required", "replay_draft_id": draft_id}
        if not isinstance(validation_gate, SkillValidationGate) or not validation_gate.is_scoped:
            return {
                "status": "rejected",
                "reason": "Resuming a draft requires a scoped SkillValidationGate",
                "replay_draft_id": draft_id,
            }
        try:
            draft = self.drafts.get(draft_id)
        except (OSError, ValueError) as error:
            return {"status": "rejected", "reason": f"Draft unavailable: {error}", "replay_draft_id": draft_id}
        prepared = draft.get("prepared_candidate")
        if not isinstance(prepared, dict):
            return {
                "status": "deferred",
                "reason": "missing_prepared_candidate",
                "replay_draft_id": draft_id,
            }
        name = str(prepared.get("name") or draft.get("skill_id") or "_maintenance")
        event_id = str(prepared.get("event_id") or "")
        action = str(prepared.get("action") or "apply")
        reason = str(prepared.get("reason") or "")
        raw_mode = prepared.get("evolution_mode", "optimization")
        evolution_mode: EvolutionMode = raw_mode if raw_mode in _VALID_MODES else "optimization"
        decision = {
            "event_id": event_id,
            "attempt_id": attempt_id,
            "replay_draft_id": draft_id,
            "evolution_mode": raw_mode,
            "proposal_ref": prepared.get("proposal_ref"),
            "proposal_hash": prepared.get("proposal_hash"),
        }

        def finish(status, msg, **extra):
            event = {**decision, "name": name, "status": status, "reason": msg,
                     **{k: v for k, v in extra.items() if k != "validation_report"}}
            result = {**event, **extra}
            try:
                self._record(name, event)
            except (OSError, RuntimeError, ValueError) as err:
                result["auxiliary_errors"] = [str(err)]
            return result

        try:
            if raw_mode not in _VALID_MODES:
                return finish("conflict", f"Invalid prepared evolution mode: {raw_mode!r}")
            if not event_id:
                return finish("deferred", "missing_prepared_event")
            # Idempotency: reuse already published result for the same event_id with 0 validation calls.
            completed = self._completed(name, event_id)
            if completed is not None:
                if completed.get("content_hash") == prepared.get("candidate_bytes_hash"):
                    return completed
                return finish("conflict", "Maintenance event has already published a different candidate")

            review = draft.get("review") or {}
            if review.get("status") != "approved" or not review.get("approved_case_hash"):
                manifest_check = validation_gate.freeze_manifest()
                if not manifest_check.reason and any(
                    case.get("archived") is not True
                    and (
                        case.get("id") == draft_id
                        or (
                            case.get("skill_id") == name
                            and case.get("split") == "development"
                            and draft.get("input_fingerprint")
                            and case.get("input_fingerprint") == draft.get("input_fingerprint")
                        )
                    )
                    for case in manifest_check.cases
                ):
                    return finish("deferred", "approval_not_finalized")
                return finish("deferred", "current_replay_not_approved")
            if (
                prepared.get("source_turn_id") != draft.get("source_turn_id")
                or prepared.get("input_fingerprint") != draft.get("input_fingerprint")
            ):
                return finish("conflict", "Prepared candidate does not match draft source identity")

            # Verify original proposal artifact exists and matches recorded proposal_hash.
            prop_path = Path(str(prepared.get("proposal_ref", "")))
            if prop_path.parent != self.root / "proposals" or prop_path.suffix != ".json":
                return finish("conflict", "Prepared proposal reference is invalid")
            reject_symlinks(prop_path)
            prop_raw = prop_path.read_text(encoding="utf-8")
            if sha(prop_raw) != prepared.get("proposal_hash"):
                return finish("conflict", "Prepared proposal hash mismatch")
            prop_doc = json.loads(prop_raw)
            if prop_doc.get("event_id") != event_id:
                return finish("conflict", "Prepared proposal belongs to a different event")
            proposal = prop_doc.get("proposal") or {}

            # Verify live baseline matches recorded baseline_identity.
            catalog = self.skills.capture_catalog()
            is_create = bool(prepared.get("is_create")) or action == "create"
            if is_create:
                if name in catalog:
                    return finish("deferred", "baseline_drifted")
                baseline = self._null_baseline(name)
            else:
                baseline = catalog.get(name)
                if baseline is None:
                    return finish("deferred", "baseline_drifted")
            if baseline.identity() != prepared.get("baseline_identity"):
                return finish("deferred", "baseline_drifted")
            decision["target"] = baseline.identity()
            decision["skill_path"] = str(baseline.path)

            # Verify the independent append-only staging event recorded candidate_hash, proposal_hash, and window_hash.
            staging_history = self._history_for(sha(str(baseline.path) + "\0" + name))
            staging_event = next(
                (
                    row
                    for row in reversed(staging_history)
                    if row.get("event_id") == event_id
                    and row.get("status") == "deferred"
                    and row.get("reason") == "current_replay_not_approved"
                    and row.get("replay_draft_id") == draft_id
                    and not row.get("reused_existing_draft")
                    and isinstance(row.get("candidate_hash"), str)
                ),
                None,
            )
            if staging_event is None:
                return finish("conflict", "Prepared candidate lacks a recorded staging event")
            if (
                staging_event.get("proposal_hash") != prepared.get("proposal_hash")
                or staging_event.get("window_hash") != prepared.get("window_hash")
                or staging_event.get("candidate_hash") != prepared.get("candidate_bytes_hash")
            ):
                return finish("conflict", "Prepared candidate metadata conflicts with recorded staging event")
            if staging_event.get("evolution_mode", "optimization") != evolution_mode:
                return finish("conflict", "Prepared candidate mode conflicts with recorded staging event")
            if (
                proposal.get("name") != name
                or proposal.get("action", "apply") != action
            ):
                return finish("conflict", "Prepared candidate does not match original proposal")

            # Verify scoring configuration and executor versions did not drift.
            current_metric_config = {
                "metric": getattr(validation_gate, "gate_metric", self.gate_metric),
                "mixed_weight": getattr(validation_gate, "mixed_weight", 0.5),
            }
            if (
                prepared.get("metric_config") != current_metric_config
                or prepared.get("executor_version") != EXECUTOR_VERSION
                or prepared.get("scoring_version") != SCORING_VERSION
            ):
                return finish("deferred", "scoring_config_drifted")

            # Freeze both windows from one manifest read using the exact exclusion fingerprint from proposal time.
            manifest_window = validation_gate.freeze_manifest()
            if manifest_window.reason:
                return finish("deferred", manifest_window.reason)
            exclude_turn_id = prepared.get("exclude_turn_id") or draft.get("source_turn_id")
            exclude_fp = prepared.get("exclude_task_fingerprint")
            if "exclude_task_fingerprint" not in prepared and isinstance(draft.get("case"), dict):
                exclude_fp = _task_fingerprint(draft["case"])
            decision["exclude_turn_id"] = exclude_turn_id
            decision["exclude_task_fingerprint"] = exclude_fp
            frozen_plan = validation_gate.resolve_plan(
                name,
                splits=("validation",),
                window=manifest_window,
                exclude_turn_id=exclude_turn_id,
                exclude_task_fingerprint=exclude_fp,
                allow_empty=(evolution_mode == "maintenance"),
                require_affected=(evolution_mode == "optimization"),
            )
            if frozen_plan.reason:
                return finish("deferred", frozen_plan.reason)
            if frozen_plan.version != prepared.get("window_hash"):
                return finish("deferred", "validation_window_drifted")

            development_plan = validation_gate.resolve_plan(
                name, splits=("development",), window=manifest_window, allow_empty=False,
            )
            if development_plan.reason:
                return finish("deferred", development_plan.reason)
            approved_case_id = str(review.get("approved_case_id") or draft_id)
            live_approved_case = next(
                (c for c in development_plan.cases if c.get("id") == approved_case_id), None
            )
            if live_approved_case is None or _replay_hash(live_approved_case) != review.get("approved_case_hash"):
                return finish("deferred", "approved_case_drifted")
            if live_approved_case.get("role") == "protected":
                return finish("deferred", "invalid_required_repair_role")
            if self._has_unfinalized_approval(development_plan):
                return finish("deferred", "approval_not_finalized")

            # Reconstruct exact candidate bytes, verify against BOTH staging event and deterministic proposal replay.
            candidate = self._load_staged_candidate(baseline, prepared)
            if candidate.content_hash != staging_event["candidate_hash"]:
                return finish("conflict", "Prepared candidate bytes do not match recorded staging hash")
            if is_create:
                recomputed = self._prepare(
                    baseline,
                    proposal.get("body"),
                    "1.0.0",
                    proposal.get("description", ""),
                    proposal.get("when_to_use", ""),
                )
            else:
                recomputed = self.apply(
                    name,
                    proposal.get("edits"),
                    event_id=event_id,
                    base_hash=baseline.content_hash,
                    description=proposal.get("description"),
                    when_to_use=proposal.get("when_to_use"),
                    reason=reason,
                    permission_mode=permission_mode,
                    authorized=authorized,
                    max_edits=prop_doc.get("edit_budget") or prepared.get("edit_budget"),
                    _prepare_only=True,
                    _expected_target=baseline,
                )
            if (
                isinstance(recomputed, dict)
                or recomputed.raw != candidate.raw
                or recomputed.content_hash != candidate.content_hash
                or recomputed.identity() != candidate.identity()
            ):
                return finish("conflict", "Prepared candidate does not match original proposal")
            if not is_create:
                self._check_focus(baseline, candidate)
                if Counter(candidate.focus_items) - Counter(baseline.focus_items):
                    return finish("rejected", "Only explicit expert annotation can add FOCUS clauses")
            elif candidate.focus_items:
                return finish("rejected", "Only explicit expert annotation can add FOCUS clauses")

            self._bind_plan_metadata(decision, frozen_plan, validation_gate, development_plan)
            decision["required_repair_case_ids"] = [approved_case_id]
            decision["approved_case_id"] = approved_case_id
            decision["approved_case_hash"] = review["approved_case_hash"]

            # Record attempt-bound proposal copy referencing the exact original proposal_hash
            # so _decision_artifact(decision, "proposal_ref", "proposals") validates cleanly.
            prop_attempt_path = self.root / "proposals" / (sha(str(event_id)) + "-" + attempt_id + ".json")
            reject_symlinks(prop_attempt_path)
            prop_attempt_text = json.dumps(
                {**decision, "proposal": proposal, "original_proposal_hash": prepared["proposal_hash"]},
                ensure_ascii=False,
                sort_keys=True,
            )
            atomic(prop_attempt_path, prop_attempt_text)
            decision["proposal_ref"] = str(prop_attempt_path)
            decision["proposal_hash"] = sha(prop_attempt_text)

            async with self._async_locks.setdefault(name, asyncio.Lock()):
                completed = self._completed(name, event_id)
                if completed is not None:
                    return completed
                scores = await self._run_gate(
                    validation_gate, baseline, candidate, decision, run_context,
                    plan=frozen_plan,
                    development_plan=development_plan,
                    required_repair_case_ids=(approved_case_id,),
                    mode=evolution_mode,
                )
                result_refs = {"validation_report": scores}
                if not scores.get("approved"):
                    reason_rej = scores.get("reason", "Validation gate rejected candidate")
                    if scores.get("execution_failed") or scores.get("deferred"):
                        return finish("deferred", reason_rej, **result_refs)
                    if not is_create:
                        self._save_rejected_edit(name, {
                            "event_id": event_id,
                            "reason": reason_rej,
                            "gate_action": scores.get("gate_action", "reject"),
                            "current_score": (scores.get("old") or {}).get("score"),
                            "candidate_score": (scores.get("candidate") or {}).get("score"),
                            "edits_summary": json.dumps(proposal.get("edits", []), ensure_ascii=False)[:800],
                            "skill_version": baseline.version,
                        })
                    return finish("rejected", reason_rej, **result_refs)
                result = self._commit(
                    baseline, candidate, event_id, reason, "validated",
                    decision=decision, report=scores, plan=frozen_plan,
                    development_plan=development_plan,
                    required_repair_case_ids=(approved_case_id,),
                    gate=validation_gate,
                    mode=evolution_mode,
                )
                if result.get("status") == "updated":
                    validation_gate.record_published(candidate, scores)
                if not is_create:
                    self._step_counts[name] = self._step_counts.get(name, 0) + 1
                return {**result, **result_refs}
        except asyncio.CancelledError:
            finish("interrupted", "Resume cancelled")
            raise
        except BudgetExceeded:
            return finish("deferred", "Maintenance budget exhausted")
        except _DeferredPublicationError as error:
            return finish("deferred", str(error))
        except ValueError as error:
            return finish("conflict" if "validation_report_ref" in decision else "rejected", str(error))
        except Exception as error:
            return finish("deferred", "Resume execution failed: " + type(error).__name__)

    def _reverify_live_replay_approval(
        self,
        name: str,
        decision: dict,
        gate: SkillValidationGate,
        plan,
        development_plan,
        required_repair_case_ids: Sequence[str],
        *,
        mode: EvolutionMode = "optimization",
    ) -> None:
        """Re-check input isolation, live replay approval, and full regression scope under the lock."""
        live_manifest = gate.freeze_manifest()
        if live_manifest.reason:
            raise ValueError(f"Validation manifest is invalid before publication: {live_manifest.reason}")
        gate.verify_independent_inputs(plan, live_manifest, skill_name=name)
        live_val = gate.resolve_plan(
            name,
            splits=("validation",),
            window=live_manifest,
            exclude_turn_id=decision.get("exclude_turn_id"),
            exclude_task_fingerprint=decision.get("exclude_task_fingerprint"),
            allow_empty=(mode == "maintenance"),
            require_affected=(mode == "optimization"),
        )
        if live_val.reason:
            raise _DeferredPublicationError(f"validation_window_drifted: {live_val.reason}")
        if live_val.version != plan.version or live_val.payload != plan.payload:
            raise _DeferredPublicationError("validation_window_drifted")
        live_dev = gate.resolve_plan(
            name, splits=("development",), window=live_manifest, allow_empty=(mode == "optimization")
        )
        draft_id = decision.get("replay_draft_id")
        if draft_id is not None or required_repair_case_ids:
            if not isinstance(draft_id, str) or not draft_id:
                raise ValueError("Required replay publication lacks a bound draft ID")
            try:
                live_draft = self.drafts.get(draft_id)
            except (OSError, ValueError) as err:
                raise ValueError(f"Replay draft is unavailable before publication: {err}") from None
            live_review = live_draft.get("review") or {}
            expected_case_id = decision.get("approved_case_id") or (
                required_repair_case_ids[0] if required_repair_case_ids else draft_id
            )
            expected_case_hash = decision.get("approved_case_hash")
            if (
                live_review.get("status") != "approved"
                or not live_review.get("approved_case_hash")
                or (expected_case_hash and live_review.get("approved_case_hash") != expected_case_hash)
                or live_review.get("approved_case_id") != expected_case_id
            ):
                raise ValueError("Replay draft approval was revoked before publication")
            if live_dev.reason or self._has_unfinalized_approval(live_dev):
                raise ValueError("Approved replay window is invalid before publication")
            for case_id in (required_repair_case_ids or (expected_case_id,)):
                live_case = next((c for c in live_dev.cases if c.get("id") == case_id), None)
                if live_case is None or _replay_hash(live_case) != live_review.get("approved_case_hash"):
                    raise ValueError("Approved replay case was archived or modified before publication")
        elif development_plan is not None and any(
            c.get("source") == "replay" for c in development_plan.cases
        ):
            if live_dev.reason or self._has_unfinalized_approval(live_dev):
                raise ValueError("Approved replay window is invalid before publication")
            live_by_id = {c.get("id"): c for c in live_dev.cases}
            for frozen_case in development_plan.cases:
                if frozen_case.get("source") != "replay":
                    continue
                cid = frozen_case.get("id")
                live_case = live_by_id.get(cid)
                if live_case is None or _replay_hash(live_case) != _replay_hash(frozen_case):
                    raise ValueError("Approved replay case was archived or modified before publication")
        # Full-regression anti-skip check scoped strictly to THIS skill:
        # additions/archives/edits to this skill's development set during validation defer cleanly;
        # changes to other skills never affect this skill's live_dev hash.
        if mode == "maintenance":
            if (
                development_plan is None
                or live_dev.reason
                or live_dev.version != development_plan.version
                or live_dev.payload != development_plan.payload
            ):
                raise _DeferredPublicationError("regression_window_drifted")
        else:
            expected_dev = live_dev if live_dev.cases else None
            if expected_dev is None and development_plan is not None:
                raise _DeferredPublicationError("regression_window_drifted")
            if expected_dev is not None:
                if expected_dev.reason or self._has_unfinalized_approval(expected_dev):
                    raise ValueError("Approved replay window is invalid before publication")
                if (
                    development_plan is None
                    or expected_dev.version != development_plan.version
                    or expected_dev.payload != development_plan.payload
                ):
                    raise _DeferredPublicationError("regression_window_drifted")
    def _has_unfinalized_approval(self, development_plan) -> bool:
        """Require each development replay case to match its live approval receipt."""
        for case in development_plan.cases:
            if case.get("source") != "replay":
                continue
            case_id = case.get("id")
            if not isinstance(case_id, str):
                return True
            try:
                draft = self.drafts.get(case_id)
            except (OSError, ValueError):
                return True
            review = draft.get("review") or {}
            if (
                review.get("status") != "approved"
                or review.get("approved_case_id") != case_id
                or review.get("approved_case_hash") != _replay_hash(case)
            ):
                return True
        return False

    def _bind_plan_metadata(self, decision: dict, plan, gate, development_plan=None) -> None:
        decision.update(
            window_hash=plan.version,
            ordered_case_ids=[case["id"] for case in plan.cases],
            executor_version=EXECUTOR_VERSION,
            scoring_version=SCORING_VERSION,
            development_window_hash=development_plan.version if development_plan else None,
            development_case_ids=[case["id"] for case in development_plan.cases] if development_plan else [],
            metric_config={
                "metric": getattr(gate, "gate_metric", self.gate_metric),
                "mixed_weight": getattr(gate, "mixed_weight", 0.5),
            },
        )

    def _save_proposal(self, decision, proposal):
        text = json.dumps({**decision, "proposal": proposal}, ensure_ascii=False, sort_keys=True)
        path = self.root / "proposals" / (sha(str(decision["event_id"])) + "-" + decision["attempt_id"] + ".json")
        reject_symlinks(path)
        atomic(path, text)
        decision.update(proposal_ref=str(path), proposal_hash=sha(text))
        if self.session is not None:
            self.session.append("skill_proposal", dict(decision), checkpoint=True)

    @staticmethod
    def _check_report(
        scores,
        baseline,
        candidate,
        decision,
        *,
        plan=None,
        development_plan=None,
        required_repair_case_ids: Sequence[str] = (),
        gate=None,
        mode: EvolutionMode = "optimization",
    ):
        if mode not in _VALID_MODES:
            raise ValueError(f"Unknown evolution mode: {mode!r}")
        if plan is None or not isinstance(gate, SkillValidationGate) or not gate.is_scoped:
            raise ValueError("Validated publication requires a frozen skill-level validation window")
        if decision.get("evolution_mode", "optimization") != mode:
            raise ValueError("Validation decision evolution_mode does not match publication mode")
        gate.verify_window_origin(
            candidate.name,
            plan,
            development_plan,
            require_live_match=False,
            mode=mode,
            exclude_turn_id=decision.get("exclude_turn_id"),
            exclude_task_fingerprint=decision.get("exclude_task_fingerprint"),
        )
        is_revoked = getattr(gate, "is_window_revoked", None)
        windows = (window for window in (plan, development_plan) if window is not None)
        if callable(is_revoked) and any(is_revoked(window.version) for window in windows):
            raise ValueError("Validation manifest or frozen window was revoked")
        if (
            decision.get("window_hash") != plan.version
            or decision.get("development_window_hash") != (development_plan.version if development_plan else None)
            or decision.get("executor_version") != EXECUTOR_VERSION
            or decision.get("scoring_version") != SCORING_VERSION
        ):
            raise ValueError("Validation decision does not match frozen window metadata")
        config = decision.get("metric_config", {})
        verify_validation_report(
            scores,
            baseline,
            candidate,
            plan=plan,
            development_plan=development_plan,
            required_repair_case_ids=required_repair_case_ids,
            require_plan=True,
            metric=config.get("metric"),
            mixed_weight=config.get("mixed_weight"),
            mode=mode,
        )

    async def _run_gate(
        self,
        gate,
        baseline,
        candidate,
        decision,
        run_context,
        *,
        plan=None,
        development_plan=None,
        required_repair_case_ids: Sequence[str] = (),
        mode: EvolutionMode = "optimization",
    ):
        if not isinstance(gate, SkillValidationGate) or not gate.is_scoped or plan is None:
            raise ValueError("Validated publication requires a frozen skill-level validation window")
        try:
            kwargs = {"context": run_context, "plan": plan}
            sig = inspect.signature(gate.evaluate)
            has_varkw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in sig.parameters.values()
            )
            if development_plan is not None and ("development_plan" in sig.parameters or has_varkw):
                kwargs["development_plan"] = development_plan
            if required_repair_case_ids and ("required_repair_case_ids" in sig.parameters or has_varkw):
                kwargs["required_repair_case_ids"] = tuple(required_repair_case_ids)
            if "mode" in sig.parameters or has_varkw:
                kwargs["mode"] = mode
            scores = await gate.evaluate(baseline, candidate, **kwargs)
            if not isinstance(scores, dict):
                raise ValueError("Invalid validation report")
        except asyncio.CancelledError:
            raise
        except BudgetExceeded:
            scores = {"approved": False, "execution_failed": True, "deferred": True,
                      "evolution_mode": mode, "reason": "validation_budget_exhausted"}
        except Exception as error:
            scores = {"approved": False, "execution_failed": True, "deferred": True,
                      "evolution_mode": mode, "reason": "Validation execution failed: " + type(error).__name__}
        scores = {
            "baseline": baseline.identity(), "candidate_identity": candidate.identity(),
            "manifest_hash": plan.version,
            **scores, "event_id": decision["event_id"], "attempt_id": decision["attempt_id"],
            "payload_attested": scores.get("baseline") == baseline.identity()
            and scores.get("candidate_identity") == candidate.identity()
            and bool(scores.get("manifest_hash")),
            "proposal_hash": decision["proposal_hash"],
        }
        report_path = self.root / "validation" / (decision["attempt_id"] + ".json")
        reject_symlinks(report_path)
        report_text = json.dumps(scores, ensure_ascii=False)
        atomic(report_path, report_text)
        decision.update(validation_report_ref=str(report_path), validation_report_hash=sha(report_text))
        if self.session is not None:
            self.session.append("skill_validation", dict(decision), checkpoint=True)
        if scores.get("approved") is True:
            self._check_report(
                scores,
                baseline,
                candidate,
                decision,
                plan=plan,
                development_plan=development_plan,
                required_repair_case_ids=required_repair_case_ids,
                gate=gate,
                mode=mode,
            )
        return scores

    def _draft_audit_key(self, draft: dict) -> str:
        """Derive the provenance audit folder key for a replay draft without mutating state."""
        prepared = draft.get("prepared_candidate")
        if isinstance(prepared, dict):
            name = str(prepared.get("name") or draft.get("skill_id") or "_maintenance")
            baseline_id = prepared.get("baseline_identity")
            if isinstance(baseline_id, dict) and isinstance(baseline_id.get("path"), str):
                return sha(baseline_id["path"] + "\0" + name)
            return self._key(name)
        return self._key(str(draft.get("skill_id") or "_maintenance"))

    def is_draft_published(self, draft: dict) -> bool:
        """Return True iff the draft's prepared candidate has already been atomically published."""
        prepared = draft.get("prepared_candidate")
        if not isinstance(prepared, dict):
            return False
        event_id = prepared.get("event_id")
        cand_hash = prepared.get("candidate_bytes_hash")
        if not isinstance(event_id, str) or not event_id or not isinstance(cand_hash, str):
            return False
        key = self._draft_audit_key(draft)
        records = self._history_for(key)
        return any(
            event.get("event_id") == event_id
            and event.get("status") == "updated"
            and event.get("content_hash") == cand_hash
            for event in reversed(records)
        )

    def latest_draft_outcome(self, draft: dict) -> dict | None:
        """Read the latest persisted resume/publication audit outcome for a replay draft."""
        prepared = draft.get("prepared_candidate")
        if not isinstance(prepared, dict):
            return None
        event_id = prepared.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            return None
        draft_id = str(draft.get("id") or "")
        key = self._draft_audit_key(draft)
        records = self._history_for(key)
        for event in reversed(records):
            if event.get("event_id") != event_id:
                continue
            status = event.get("status")
            if status == "updated":
                return dict(event)
            if (
                event.get("replay_draft_id") == draft_id
                and status in {"rejected", "deferred", "conflict", "interrupted"}
                and event.get("reason") != "current_replay_not_approved"
            ):
                return dict(event)
        return None

    def inspect_draft(self, draft_id: str) -> dict:
        """Read-only verified inspection of a replay draft, its proposal, baseline drift, and diff.

        Reuses the same `proposals/` and `candidates/` path containment, symlink rejection, and
        SHA-256 hash checks enforced by `resume_draft()`, never trusting caller-supplied paths.

        Args:
            draft_id: Replay draft identifier in `ReplayDraftStore`.

        Returns:
            dict: Verified read-only inspection payload including `review_snapshot`, `diff`,
            `suggested_acceptance`, `baseline_drifted`, `published`, and `latest_outcome`.
        """
        draft = self.drafts.get(draft_id)
        review = draft.get("review") or {}
        review_status = str(review.get("status") or "pending")
        prepared = draft.get("prepared_candidate")
        prepared = prepared if isinstance(prepared, dict) else None
        skill_id = str((prepared or {}).get("name") or draft.get("skill_id") or "")
        action = str((prepared or {}).get("action") or "apply")
        is_create = bool((prepared or {}).get("is_create")) or action == "create"
        evolution_mode = str((prepared or {}).get("evolution_mode") or "maintenance")
        published = self.is_draft_published(draft)
        latest_outcome = self.latest_draft_outcome(draft)

        proposal: dict = {}
        proposal_error: str | None = None
        suggested_acceptance: dict | None = None
        suggestion_warning: str | None = None
        reasoning = strip_ansi(str((prepared or {}).get("reason") or "")).strip()

        if prepared is not None:
            event_id = str(prepared.get("event_id") or "")
            prop_ref = prepared.get("proposal_ref")
            prop_hash = prepared.get("proposal_hash")
            if isinstance(prop_ref, str) and prop_ref:
                try:
                    prop_path = Path(prop_ref)
                    if prop_path.parent != self.root / "proposals" or prop_path.suffix != ".json":
                        raise ValueError("Prepared proposal reference is invalid")
                    reject_symlinks(prop_path)
                    prop_raw = prop_path.read_text(encoding="utf-8")
                    if prop_hash is not None and sha(prop_raw) != prop_hash:
                        raise ValueError("Prepared proposal hash mismatch")
                    prop_doc = json.loads(prop_raw)
                    if event_id and prop_doc.get("event_id") != event_id:
                        raise ValueError("Prepared proposal belongs to a different event")
                    raw_proposal = prop_doc.get("proposal")
                    if isinstance(raw_proposal, dict):
                        proposal = raw_proposal
                        if not reasoning and isinstance(proposal.get("reasoning"), str):
                            reasoning = strip_ansi(proposal["reasoning"]).strip()
                        suggested_acceptance, suggestion_warning = parse_suggested_acceptance(proposal)
                except (OSError, ValueError, TypeError) as err:
                    proposal_error = str(err)

        catalog = self.skills.capture_catalog()
        baseline_drifted = False
        candidate_error: str | None = None
        diff_text: str | None = None
        candidate_body: str | None = None
        candidate_description = ""
        candidate_when_to_use = ""
        candidate_version = ""
        baseline_version = ""
        metadata_changes: list[str] = []

        if prepared is not None:
            if is_create:
                baseline_drifted = (not published) and (skill_id in catalog)
                baseline = self._null_baseline(skill_id) if is_skill_name(skill_id) else None
            else:
                live = catalog.get(skill_id)
                baseline = live
                if not published:
                    baseline_drifted = live is None or live.identity() != prepared.get("baseline_identity")
                if live is not None:
                    baseline_version = live.version

            if not published and not baseline_drifted and baseline is not None:
                try:
                    candidate = self._load_staged_candidate(baseline, prepared)
                    candidate_body = strip_ansi(candidate.body)
                    candidate_description = strip_ansi(candidate.description)
                    candidate_when_to_use = strip_ansi(candidate.when_to_use)
                    candidate_version = candidate.version
                    if not is_create:
                        old_for_diff = strip_ansi(baseline.body)
                        new_for_diff = candidate_body
                        if old_for_diff and not old_for_diff.endswith("\n"):
                            old_for_diff += "\n"
                        if new_for_diff and not new_for_diff.endswith("\n"):
                            new_for_diff += "\n"
                        diff_text = generate_unified_diff(
                            f"{skill_id}/SKILL.md",
                            old_for_diff,
                            new_for_diff,
                        )
                        if candidate.description != baseline.description:
                            metadata_changes.append(
                                f"描述变更：{strip_ansi(baseline.description)} → {candidate_description}"
                            )
                        if candidate.when_to_use != baseline.when_to_use:
                            metadata_changes.append(
                                f"适用场景变更：{strip_ansi(baseline.when_to_use)} → {candidate_when_to_use}"
                            )
                except (OSError, ValueError, TypeError) as err:
                    candidate_error = str(err)

        review_snapshot = {
            "draft_id": draft_id,
            "review_status": review_status,
            "candidate_bytes_hash": (prepared or {}).get("candidate_bytes_hash"),
            "proposal_hash": (prepared or {}).get("proposal_hash"),
            "baseline_identity": (prepared or {}).get("baseline_identity"),
        }

        return {
            "draft": draft,
            "draft_id": draft_id,
            "skill_id": skill_id,
            "review_status": review_status,
            "action": action,
            "is_create": is_create,
            "evolution_mode": evolution_mode,
            "replayable": bool(draft.get("replayable")),
            "replay_reason": strip_ansi(str(draft.get("reason") or "")),
            "feedback_summary": strip_ansi(str(draft.get("feedback_summary") or "")),
            "reasoning": reasoning,
            "published": published,
            "latest_outcome": latest_outcome,
            "baseline_drifted": baseline_drifted,
            "baseline_version": baseline_version,
            "candidate_version": candidate_version,
            "diff": diff_text,
            "metadata_changes": metadata_changes,
            "candidate_body": candidate_body,
            "candidate_description": candidate_description,
            "candidate_when_to_use": candidate_when_to_use,
            "suggested_acceptance": suggested_acceptance,
            "suggestion_warning": suggestion_warning,
            "proposal_error": proposal_error,
            "candidate_error": candidate_error,
            "review_snapshot": review_snapshot,
            "has_prepared_candidate": prepared is not None,
        }
