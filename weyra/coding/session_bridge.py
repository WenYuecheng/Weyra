"""会话存储与上下文投影解耦适配器 (Context-Session Bridge Adapter)。

【架构定位与设计哲学】
本模块遵循适配器模式（Adapter Pattern），在底层持久化会话存储（SessionStore）与
高层上下文管理器（ContextManager）之间建立轻量隔离桥梁。
使上下文投影逻辑（`project`）在未来演进支持视图过滤、动态脱敏或虚拟分支重放时，
无需直接修改底层的 SQLite WAL 事件存储实现。
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

from weyra.contracts import Message, canonical
from weyra.memory import MemoryRecord, MemoryStore, memory_content_allowed, render_memory
from weyra.output import prune_tool_result, truncate_head


_MEMORY_TOOLS = {"memory_search", "memory_save", "memory_delete"}
_SEARCH_UNAVAILABLE = "Memory search results are unavailable. Search again for current memory."
_LOGGER = logging.getLogger(__name__)


def memory_reference(store: MemoryStore, item: MemoryRecord) -> dict:
    """Identify a specific version in the current project's memory directory."""
    return {
        "memory_id": item["id"],
        "memory_path": str(store.root / (item["id"] + ".md")),
        "memory_hash": item["content_hash"],
        "memory_version": item["version"],
    }


class ContextSessionBridge:
    """会话存储适配桥接器 (Context-Session Bridge Adapter)。

    代理底层存储操作并隔离上下文投影边界。
    """

    def __init__(self, store, memory: MemoryStore | None = None):
        """初始化会话桥接器 (Initialize ContextSessionBridge)。

        Args:
            store: 底层持久化会话存储实例 (SessionStore)。
        """
        self.store = store
        self.memory = memory

    def project(self, leaf: str | None = None) -> list[Message]:
        """Return the branch's model-visible messages using the current memory snapshot."""
        return self._memory_view(self.store.project(leaf), leaf=leaf)

    def summary_view(self, messages: list[Message]) -> list[Message]:
        """Keep durable memories out of derived summaries and preserve tool pairing."""
        return self._memory_view(messages, for_summary=True)

    def _current_memory(self, reference: dict, records: dict[str, MemoryRecord]) -> str:
        if self.memory is None:
            return ""
        path = reference.get("memory_path")
        if not isinstance(path, str):
            return ""
        # Older direct recalls carried only the path, hash and numeric version.
        name = reference.get("memory_id", Path(path).stem)
        if not isinstance(name, str) or name not in records:
            return ""
        record = records[name]
        expected = memory_reference(self.memory, record)
        if type(reference.get("memory_version")) is not int or any(
            reference.get(key) != expected[key]
            for key in ("memory_path", "memory_hash", "memory_version")
        ):
            return ""
        return render_memory(record)

    def _memory_view(
        self, messages: list[Message], *, leaf: str | None = None, for_summary: bool = False
    ) -> list[Message]:
        calls = {call.id: call.name for message in messages for call in message.tool_calls
                 if call.name in _MEMORY_TOOLS}
        search_ids = {
            message.tool_call_id for message in messages
            if message.role == "tool"
            and calls.get(message.tool_call_id, message.name) == "memory_search"
        }
        active = self.memory is not None and not for_summary
        results = {}
        if active and search_ids:
            results = {
                entry["data"]["call_id"]: entry["data"].get("structured")
                for entry in self.store.chain(leaf)
                if entry["kind"] == "tool_result"
                and entry["data"].get("name") == "memory_search"
                and entry["data"].get("status") == "success"
                and entry["data"].get("call_id") in search_ids
            }
        records = {}
        if self.memory is not None and active and (
            results or any(message.source == "memory" for message in messages)
        ):
            try:
                records = self.memory.model_records()
            except (OSError, ValueError) as error:
                _LOGGER.debug("Memory projection skipped (%s)", type(error).__name__)
        visible = []
        for message in messages:
            if message.source == "memory":
                content = self._current_memory(message.provider_data, records)
                if content:
                    visible.append(replace(message, content=content))
                continue
            name = calls.get(message.tool_call_id, message.name)
            if message.role == "tool" and name == "memory_search":
                result = results.get(message.tool_call_id)
                refs = result.get("memory_refs") if isinstance(result, dict) else None
                blocks = (
                    [self._current_memory(ref, records) if isinstance(ref, dict) else ""
                     for ref in refs]
                    if isinstance(refs, list) else None
                )
                content = _SEARCH_UNAVAILABLE
                if blocks is not None and all(blocks):
                    content = truncate_head("\n".join(blocks)).content
                    # A later context reduction may already have pruned this exact result.
                    if message.content == prune_tool_result(content):
                        content = message.content
                message = replace(message, content=content)
            elif message.role == "tool" and name in {"memory_save", "memory_delete"}:
                # Older acknowledgements included the entire saved body. Only disclose
                # a short status, or metadata from the current body-free receipt.
                content = "Memory operation result omitted."
                if active:
                    try:
                        receipt = json.loads(message.content)
                    except ValueError:
                        receipt = None
                    if isinstance(receipt, dict) and receipt and set(receipt) <= {
                        "id", "version", "content_hash", "status", "deleted",
                    } and memory_content_allowed(canonical(receipt)):
                        content = canonical(receipt)
                    else:
                        status = message.provider_data.get("tool_status")
                        if status in {"success", "denied", "invalid", "error", "cancelled"}:
                            content = f"Memory operation status: {status}."
                message = replace(message, content=content)
            elif any(call.name in _MEMORY_TOOLS for call in message.tool_calls):
                message = replace(message, tool_calls=tuple(
                    replace(call, arguments={})
                    if call.name in _MEMORY_TOOLS
                    else call for call in message.tool_calls
                ))
            visible.append(message)
        return visible

    def __getattr__(self, name):
        """透明转发底层 SessionStore 的其他属性与方法 (Delegate to SessionStore)。

        Args:
            name: 属性名。

        Returns:
            Any: 底层 SessionStore 对应的属性或方法。
        """
        return getattr(self.store, name)
