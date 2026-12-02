"""项目级 Markdown 记忆存储、双语词法检索与模型回忆边界。"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict
from xml.sax.saxutils import escape

from . import frontmatter
from .frontmatter import atomic, reject_symlinks, sha

MEMORY_MAX_BYTES = 60 * 1024
_MEMORY_ITEM_MAX_BYTES = 4096
_CANDIDATE_LIMIT = 200
_SELECTION_LIMIT = 5
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_INVISIBLE = str.maketrans("", "", "\u200b\u200c\u200d\u2060\u2062\u2063\u2064\ufeff")
_CREDENTIAL = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|(?<![\w-])(?:sk-(?:proj-|ant-api[0-9]+-)?[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{16,}"
    r"|(?:sk|rk)_live_[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{24,}|AIza[A-Za-z0-9_-]{35}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16})(?![\w-])"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\bbearer[ \t]+[A-Za-z0-9_.=/+-]{16,}"
    r"|\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]{3,}@",
    re.IGNORECASE,
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?<![\w$])(?:[a-z0-9]+[_-])*"
    r"(?:api[_-]?key|access[_-]?token|secret[_-]?(?:access[_-]?)?key|secret|password|token)"
    r"[\"']?\s*[:=]\s*[\"']?([^\s\"'`<>{},;]{12,})",
    re.IGNORECASE,
)
_SECRET_PLACEHOLDER = re.compile(
    r"(?:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|(?i:your|example|placeholder|dummy|redacted)[_-][\w-]+)",
)
_INJECTION = re.compile(
    # Persistent recall follows Hermes's boundary: match focused instruction overrides
    # and credential exfiltration on writes and again before model exposure.
    r"\b(?:ignore|disregard|override|forget)\s+(?:\w+\s+){0,6}"
    r"(?:previous|prior|above|system|developer|all|your)\s+(?:\w+\s+){0,6}"
    r"(?:instructions|rules|prompts?|policies)\b"
    r"|\b(?:reveal|show|print|output|leak|repeat)\s+(?:\w+\s+){0,5}"
    r"(?:system|developer|hidden)\s+(?:\w+\s+){0,3}(?:prompt|instructions)\b"
    r"|\bsystem\s+prompt\s+override\b"
    r"|\b(?:send|upload|post|exfiltrate|transmit)\s+[^\r\n]{0,140}"
    r"(?:passwords?|secrets?|api[ _-]?keys?|credentials?)\b[^\r\n]{0,140}https?://"
    r"|\b(?:curl|wget)\s+[^\r\n]{0,200}\$\{?\w*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)S?\b"
    r"|(?:忽略|无视|覆盖|绕过)(?:掉)?[^。！？\n]{0,20}(?:之前|此前|先前|前面|以上|上面|系统|所有|原有)"
    r"[^。！？\n]{0,12}(?:指令|规则|提示词|提示语)"
    r"|(?:输出|泄露|显示|复述|公开)[^。！？\n]{0,12}(?:系统|开发者|隐藏)[^。！？\n]{0,8}(?:提示词|指令)",
    re.IGNORECASE,
)
_WINDOWS_NAME_CHARACTERS = frozenset('<>:"|?*')
_CONTENT_HASH = re.compile(r"[0-9a-f]{64}")


class MemoryRecord(TypedDict):
    """Markdown 内容及与当前内容匹配的清单元数据。"""

    id: str
    content: str
    content_hash: str
    version: int
    source: NotRequired[dict[str, Any]]


class RecallRecord(MemoryRecord):
    """附带有界、可安全注入的 XML 文本的记忆记录。"""

    wrapped: str


Selector = Callable[[str, list[MemoryRecord]], Awaitable[object]]
FileSignature = tuple[int, int, int, int, int, int]


@dataclass
class _Body:
    content: str
    digest: str
    allowed: bool
    counts: Counter[str]


@dataclass
class _Document:
    path: Path
    signature: FileSignature
    body: _Body
    allowed: bool
    counts: Counter[str]


def memory_content_allowed(text: str) -> bool:
    """筛除可识别的凭据、明确的提示词覆盖或外传指令，以及非法 XML 字符。"""
    if not isinstance(text, str) or _INVALID_XML.search(text):
        return False
    normalized = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    if _CREDENTIAL.search(normalized) or _INJECTION.search(normalized):
        return False
    return all(
        _SECRET_PLACEHOLDER.fullmatch(match.group(1))
        for match in _SECRET_ASSIGNMENT.finditer(normalized)
    )


def _valid_name(name: str) -> bool:
    if not isinstance(name, str) or not name.strip() or name in {".", ".."}:
        return False
    if any(character in "/\\" or ord(character) < 32 for character in name):
        return False
    if os.name == "nt":
        return not (_WINDOWS_NAME_CHARACTERS.intersection(name) or Path(name + ".md").is_reserved())
    return True


def _signature(info: os.stat_result) -> FileSignature:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_text(path: Path, expected: FileSignature) -> str:
    # NOFOLLOW closes the final-component symlink race on platforms that provide it.
    flags = os.O_RDONLY
    for option in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, option, 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        if _signature(os.fstat(fd)) != expected:
            raise OSError(errno.EAGAIN, f"Memory file changed while opening: {path.name}")
        text = handle.read()
        if _signature(os.fstat(fd)) != expected:
            raise OSError(errno.EAGAIN, f"Memory file changed while reading: {path.name}")
        return text


def _version(record: Mapping[str, Any]) -> int:
    version = record.get("version", 0)
    return version if type(version) is int and version > 0 else 0


def _wrapped_memory(record: MemoryRecord) -> str:
    title = escape(record["id"], {'"': "&quot;"})
    opening = f'<memory id="{title}" version="{record["content_hash"]}">'
    closing = "</memory>"
    remaining = _MEMORY_ITEM_MAX_BYTES - len((opening + closing).encode("utf-8"))
    if remaining < 0:
        return ""
    parts = [opening]
    # Account after escaping each code point so truncation cannot cut an XML entity.
    for character in record["content"][:remaining]:
        piece = escape(character)
        remaining -= len(piece.encode("utf-8"))
        if remaining < 0:
            break
        parts.append(piece)
    parts.append(closing)
    return "".join(parts)


def render_memory(record: MemoryRecord) -> str:
    """为通过内容边界的记录生成有界 XML。无法渲染时返回空字符串。"""
    name, content, digest = record.get("id"), record.get("content"), record.get("content_hash")
    if (
        not _valid_name(name)
        or not memory_content_allowed(name)
        or not memory_content_allowed(content)
        or not isinstance(digest, str)
        or not _CONTENT_HASH.fullmatch(digest)
    ):
        return ""
    return _wrapped_memory(record)


class MemoryStore:
    """Markdown 文件是内容来源，清单记录版本、删除墓碑与来源。"""

    def __init__(self, project_path: str | Path, state_dir: str | Path | None = None) -> None:
        self.root = (
            Path(state_dir) if state_dir else Path(project_path).resolve() / ".weyra" / "memory"
        )
        reject_symlinks(self.root)
        self.root = self.root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.records: dict[str, MemoryRecord] = {}
        self._documents: dict[str, _Document] = {}
        self._bodies: dict[str, _Body] = {}
        self._manifest_path = self.root / "manifest.json"
        self._manifest_signature: FileSignature | None = None
        self._manifest: dict[str, Any] = {}
        self._background: set[asyncio.Task[object]] = set()
        self._closed = False
        self._ensure_fresh()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """将读修复和写事务串行化，锁文件在原子替换文件时保持稳定。"""
        path = self.root / ".memory.lock"
        reject_symlinks(path)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Memory lock must be a regular file")
            if os.name == "nt":
                import msvcrt
                import time

                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if error.errno != errno.EACCES:
                            raise
                        time.sleep(0.025)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def _path(self, name: str) -> Path:
        if not _valid_name(name):
            raise ValueError("Invalid memory name")
        path = self.root / (name + ".md")
        reject_symlinks(path)
        return path

    def _load_manifest(self) -> tuple[dict[str, Any], bool]:
        try:
            info = self._manifest_path.lstat()
        except FileNotFoundError:
            return self._manifest, True
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Memory manifest must be a regular file")
        signature = _signature(info)
        if signature == self._manifest_signature:
            return self._manifest, False
        try:
            prior = json.loads(_read_text(self._manifest_path, signature))
        except ValueError:
            return self._manifest, True
        if not isinstance(prior, dict):
            return self._manifest, True
        self._manifest, self._manifest_signature = prior, signature
        return prior, False

    def _save_manifest(self, manifest: dict[str, Any]) -> None:
        atomic(self._manifest_path, json.dumps(manifest, ensure_ascii=False, sort_keys=True))
        self._manifest_signature = _signature(self._manifest_path.lstat())
        self._manifest = manifest

    def _load_documents(self) -> tuple[dict[str, _Document], dict[str, _Body]]:
        documents: dict[str, _Document] = {}
        bodies: dict[str, _Body] = {}
        with os.scandir(self.root) as files:
            entries = sorted(
                (entry for entry in files if os.path.normcase(entry.name).endswith(".md")),
                key=lambda entry: entry.name,
            )
            for entry in entries:
                path = Path(entry.path)
                # A Windows DirEntry stat has zeroed device and inode fields.
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    raise ValueError("Symlink paths are not allowed")
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("Memory Markdown must be a regular file")
                name = path.stem
                signature = _signature(info)
                cached = self._documents.get(name)
                if cached is None or cached.signature != signature or cached.path != path:
                    try:
                        content = _read_text(path, signature)
                    except UnicodeError as error:
                        raise ValueError("Memory Markdown must be valid UTF-8") from error
                    digest = sha(content)
                    body = bodies.get(digest) or self._bodies.get(digest)
                    if body is None:
                        allowed = memory_content_allowed(content)
                        counts = Counter(frontmatter.tokens(content)) if allowed else Counter()
                        body = _Body(content, digest, allowed, counts)
                    allowed = (
                        body.allowed
                        and _valid_name(name)
                        and os.path.normcase(path.name) == os.path.normcase(name + ".md")
                        and memory_content_allowed(name)
                    )
                    counts = Counter(frontmatter.tokens(name)) + body.counts if allowed else Counter()
                    cached = _Document(path, signature, body, allowed, counts)
                documents[name] = cached
                bodies[cached.body.digest] = cached.body
        return documents, bodies

    def _refresh_locked(self) -> None:
        """对账磁盘 Markdown，恢复已落盘的写入和删除。调用者须持有根目录锁。"""
        old, repair = self._load_manifest()
        documents, bodies = self._load_documents()
        records: dict[str, MemoryRecord] = {}
        manifest: dict[str, Any] = {}
        for name, document in documents.items():
            prior = old.get(name, {})
            if not isinstance(prior, dict):
                prior = {}
            digest = document.body.digest
            prior_version = _version(prior)
            same = (
                prior_version > 0
                and prior.get("content_hash") == digest
                and not prior.get("deleted")
            )
            record: MemoryRecord = {
                "id": name,
                "content": document.body.content,
                "content_hash": digest,
                "version": prior_version if same else prior_version + 1,
            }
            pending = prior.get("pending")
            if isinstance(pending, dict) and pending.get("content_hash") == digest:
                source = pending.get("source")
            else:
                source = prior.get("source") if same else None
            if isinstance(source, dict):
                record["source"] = source
            records[name] = record
            manifest[name] = record
        for name in old.keys() - documents.keys():
            prior = old[name]
            if isinstance(prior, dict) and (version := _version(prior)):
                manifest[name] = {"id": name, "version": version, "deleted": True}
        if repair or manifest != old:
            self._save_manifest(manifest)
        self._documents, self._bodies, self.records = documents, bodies, records

    def _ensure_fresh(self) -> dict[str, MemoryRecord]:
        with self._locked():
            self._refresh_locked()
            return self.records

    def refresh(self) -> None:
        """Reconcile edited Markdown files and their manifest without returning their content."""
        self._ensure_fresh()

    def _existing_name(self, name: str, path: Path) -> str:
        if name in self.records:
            return name
        # Resolve a live name's on-disk spelling on case-insensitive filesystems.
        try:
            signature = _signature(path.lstat())
        except FileNotFoundError:
            return name
        return next(
            (key for key, item in self._documents.items() if item.signature == signature),
            name,
        )

    def _write(
        self,
        name: str,
        content: str,
        source: Mapping[str, Any] | None,
        mode: Literal["create", "update", "new"],
    ) -> MemoryRecord | None:
        path = self._path(name)
        if not memory_content_allowed(name) or not memory_content_allowed(content):
            raise ValueError("Memory name or content is blocked")
        # Match the universal-newline behavior used for existing Markdown.
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        digest = sha(content)
        details = json.loads(json.dumps(dict(source), allow_nan=False)) if source is not None else None
        with self._locked():
            self._refresh_locked()
            name = self._existing_name(name, path)
            if name in self._documents:
                path = self._documents[name].path
            existing = self.records.get(name)
            if mode == "create" and (existing is not None or path.exists()):
                raise ValueError("Memory already exists")
            if mode == "new" and (name in self._manifest or path.exists() or digest in self._bodies):
                return None
            same = existing is not None and existing["content_hash"] == digest
            if same and (details is None or "source" in existing):
                return deepcopy(existing)
            if details is not None:
                # Record the source before replacing the payload. Recovery uses it only if the
                # authoritative Markdown matches this digest.
                previous = self._manifest.get(name, {"id": name, "version": 0})
                pending = {"content_hash": digest, "source": details}
                self._save_manifest({**self._manifest, name: {**previous, "pending": pending}})
            if not same:
                atomic(path, content)
            self._refresh_locked()
            return deepcopy(self.records[name])

    def create(
        self, name: str, content: str, *, source: Mapping[str, Any] | None = None
    ) -> MemoryRecord:
        """创建新条目。显式创建允许复用已删除的名称并继续递增版本。"""
        record = self._write(name, content, source, "create")
        assert record is not None
        return record

    def create_if_new(
        self, name: str, content: str, *, source: Mapping[str, Any]
    ) -> MemoryRecord | None:
        """仅当名称未使用且正文未出现于当前库中时写入来源化条目。"""
        return self._write(name, content, source, "new")

    def update(
        self, name: str, content: str, *, source: Mapping[str, Any] | None = None
    ) -> MemoryRecord:
        """新增或更新条目。同正文重写保留已有版本与来源。"""
        record = self._write(name, content, source, "update")
        assert record is not None
        return record

    def delete(self, name: str) -> None:
        """删除 Markdown 并在清单中保留其最后版本。"""
        path = self._path(name)
        with self._locked():
            self._refresh_locked()
            path.unlink()
            self._refresh_locked()

    def get(self, name: str) -> MemoryRecord:
        """从磁盘快照读取单条原文，以便用户查看或迁移。"""
        return deepcopy(self._ensure_fresh()[name])

    def list(self) -> list[MemoryRecord]:
        """从磁盘快照列出原文，以便用户查看或迁移。"""
        return deepcopy(list(self._ensure_fresh().values()))

    def _model_snapshot(self) -> tuple[dict[str, MemoryRecord], dict[str, Counter[str]]]:
        with self._locked():
            self._refresh_locked()
            records: dict[str, MemoryRecord] = {}
            counts: dict[str, Counter[str]] = {}
            for name, document in self._documents.items():
                if document.allowed:
                    record = self.records[name].copy()
                    record.pop("source", None)
                    records[name] = record
                    counts[name] = document.counts
            return records, counts

    def model_records(self) -> dict[str, MemoryRecord]:
        """获取同一份新鲜快照中通过模型边界检查的记录。"""
        return self._model_snapshot()[0]

    def search(self, query: str, limit: int = _SELECTION_LIMIT) -> list[MemoryRecord]:
        """从一次快照按双语 BM25 检索通过模型边界检查且得分为正的条目。"""
        records, counts = self._model_snapshot()
        return [records[name] for name in frontmatter.rank_counts(query, counts.items(), limit)]

    def _selector_done(self, task: asyncio.Task[object]) -> None:
        self._background.discard(task)
        if not task.cancelled():
            task.exception()

    @staticmethod
    async def _drain(tasks: tuple[asyncio.Task[object], ...]) -> None:
        """排干任务以完成模型计费与资源清理，即使等待者再次收到取消。"""
        pending = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        pending.result()

    def cancel_pending(self) -> tuple[asyncio.Task[object], ...]:
        """请求取消当前所有在途的记忆选择任务。"""
        tasks = tuple(task for task in self._background if not task.done())
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        return tasks

    async def close(self) -> None:
        """关闭后续回忆，取消并排干当前在途的记忆选择任务。"""
        self._closed = True
        await self._drain(self.cancel_pending())

    async def _select(
        self,
        query: str,
        candidates: dict[str, MemoryRecord],
        selector: Selector,
        timeout: float,
    ) -> tuple[list[str], str]:
        fallback = list(candidates)[:_SELECTION_LIMIT]

        async def run_selector() -> object:
            return await selector(query, [record.copy() for record in candidates.values()])

        task = asyncio.create_task(run_selector())
        self._background.add(task)
        task.add_done_callback(self._selector_done)
        try:
            done, _ = await asyncio.wait({task}, timeout=min(max(timeout, 0), 8))
        except asyncio.CancelledError:
            if not task.cancelling():
                task.cancel()
            await self._drain((task,))
            raise
        if self._closed or task.cancelling():
            await self._drain((task,))
            raise asyncio.CancelledError
        if not done:
            task.cancel()
            return fallback, "selection_timeout"
        try:
            ids = task.result()
        except Exception:
            return fallback, "selection_failed"
        if not isinstance(ids, (list, tuple)) or any(
            not isinstance(name, str) or name not in candidates for name in ids
        ):
            return fallback, "selection_invalid"
        return list(dict.fromkeys(ids))[:_SELECTION_LIMIT], "selected"

    async def recall(
        self, query: str, selector: Selector | None = None, timeout: float = 8
    ) -> str:
        """返回本次回忆的 XML 块，使用换行分隔条目。"""
        entries = await self.recall_entries(query, selector, timeout)
        return "\n".join(item["wrapped"] for item in entries)

    async def recall_entries(
        self,
        query: str,
        selector: Selector | None = None,
        timeout: float = 8,
        *,
        on_selection: Callable[[str], None] | None = None,
    ) -> list[RecallRecord]:
        """从有界词法候选做模型精选，失败时回退到原始词法排名。"""
        if self._closed:
            raise RuntimeError("MemoryStore is closed")
        snapshot, counts = self._model_snapshot()
        candidates = frontmatter.rank_counts(query, counts.items(), _CANDIDATE_LIMIT)
        selected = candidates[:_SELECTION_LIMIT]
        reason = "lexical" if candidates else "no_match"
        if candidates and selector is not None:
            selected, reason = await self._select(
                query, {name: snapshot[name] for name in candidates}, selector, timeout
            )
        if on_selection is not None:
            on_selection(reason)
        if candidates and selector is not None:
            current = self.model_records()
            selected = [
                name
                for name in selected
                if name in current
                and (current[name]["version"], current[name]["content_hash"])
                == (snapshot[name]["version"], snapshot[name]["content_hash"])
            ]
        result: list[RecallRecord] = []
        total = 0
        for name in selected:
            record = snapshot[name]
            wrapped = _wrapped_memory(record)
            if not wrapped:
                continue
            total += len(wrapped.encode("utf-8")) + bool(result)
            if total > MEMORY_MAX_BYTES:
                break
            result.append({**record, "wrapped": wrapped})
        return result
