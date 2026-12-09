"""TUI 客户端响应式状态容器与状态规约器（UI State Container & Reducer）。

架构定位与设计哲学:
    本模块遵循单向数据流（Unidirectional Data Flow）与 Redux 状态规约设计原则。
    负责在客户端内存中维护 UI 的只读响应式快照（UIState），
    通过接收服务端的全量快照（apply_snapshot）或增量事件（apply_event）进行局部原子更新，
    避免 UI 组件直接穿透调用底层服务导致状态撕裂（State Tearing）。
"""

from __future__ import annotations


import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from weyra.events import AppEvent
from weyra.service import StateSnapshot


@dataclass
class UIState:
    """TUI 客户端只读响应式展示状态快照 (Reactive Snapshot of UI Presentation State)。

    【架构定位】
    维护终端前端的纯展示状态（会话 ID、当前活动模型、活动状态、预算计量及待审批状态），
    由后端权威事件驱动单向刷新。
    """

    project_path: Path = field(default_factory=Path.cwd)
    project_name: str = ""
    session_id: str = "default"
    permission_mode: str = "default"
    activity: str = "idle"
    main_model: str = "unknown"
    routes: dict[str, Any] = field(default_factory=dict)
    calls: int = 0
    tokens: int = 0
    cost_cny: str | None = None
    is_cost_reliable: bool = False
    active_tool_count: int = 0
    is_compacting: bool = False
    is_cancelling: bool = False
    is_evolving: bool = False
    skill_validation_running: bool = False
    skill_validation_queued: bool = False
    pending_skill_count: int = 0
    pending_skill_drafts: list[dict[str, Any]] = field(default_factory=list)
    skill_validations: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_approval: dict[str, Any] | None = None
    input_history: list[str] = field(default_factory=list)
    history_index: int = -1
    ascii_only: bool = False
    no_color: bool = False

    @classmethod
    def create(cls, project_path: Path, *, ascii_only: bool = False) -> UIState:
        """从项目工程根目录与环境配置初始化 TUI 状态快照。"""
        no_color = bool(os.environ.get("NO_COLOR", "").strip())
        return cls(
            project_path=project_path,
            project_name=project_path.name,
            ascii_only=ascii_only,
            no_color=no_color,
        )

    def apply_snapshot(self, snapshot: StateSnapshot) -> None:
        """从后端权威 StateSnapshot 快照全量刷新响应式状态字段 (Update State from Authoritative Snapshot)。

        Args:
            snapshot: 服务端下发的全量状态快照对象。
        """
        self.session_id = snapshot.session.get("session_id", self.session_id)
        self.permission_mode = snapshot.permission_mode
        self.activity = snapshot.activity
        self.is_compacting = snapshot.activity == "compacting"
        self.is_cancelling = snapshot.activity == "cancelling"
        self.is_evolving = bool(getattr(snapshot, "is_evolving", False))
        self.skill_validation_running = bool(getattr(snapshot, "skill_validation_running", False))
        self.skill_validation_queued = bool(getattr(snapshot, "skill_validation_queued", False))
        self.pending_skill_count = int(getattr(snapshot, "pending_skill_count", 0) or 0)
        self.pending_skill_drafts = list(getattr(snapshot, "pending_skill_drafts", []) or [])
        self.skill_validations = dict(getattr(snapshot, "skill_validations", {}) or {})
        self.routes = snapshot.routes
        if "main" in snapshot.routes:
            self.main_model = snapshot.routes["main"].get("model", "unknown")

        b = snapshot.budget
        self.calls = b.get("calls", 0)
        self.tokens = b.get("tokens", 0)
        self.cost_cny = b.get("cost_cny", "0")
        self.is_cost_reliable = b.get("is_cost_reliable", False)

        bg = snapshot.background
        self.active_tool_count = bg.get("active_tools_count", 0)

        # 提取未决审批请求
        if snapshot.pending_approvals:
            self.pending_approval = snapshot.pending_approvals[0]
        else:
            self.pending_approval = None

    def apply_event(self, event: AppEvent) -> None:
        """根据瞬态领域事件对展示状态执行单向 Reducer 归约 (Reduce Event into Presentation State)。

        Args:
            event: 领域应用事件对象 AppEvent。
        """
        kind = event.kind
        data = event.data

        if kind == "state_changed":
            # StateSnapshot 字典载荷状态同步
            if "session" in data and "budget" in data:
                self.session_id = data.get("session", {}).get("session_id", self.session_id)
                self.permission_mode = data.get("permission_mode", self.permission_mode)
                self.activity = data.get("activity", self.activity)
                self.is_compacting = self.activity == "compacting"
                self.is_cancelling = self.activity == "cancelling"
                if "is_evolving" in data:
                    self.is_evolving = bool(data.get("is_evolving"))
                if "skill_validation_running" in data:
                    self.skill_validation_running = bool(data.get("skill_validation_running"))
                if "skill_validation_queued" in data:
                    self.skill_validation_queued = bool(data.get("skill_validation_queued"))
                if "pending_skill_count" in data:
                    self.pending_skill_count = int(data.get("pending_skill_count") or 0)
                if "pending_skill_drafts" in data and isinstance(data.get("pending_skill_drafts"), list):
                    self.pending_skill_drafts = list(data["pending_skill_drafts"])
                if "skill_validations" in data and isinstance(data.get("skill_validations"), dict):
                    self.skill_validations = dict(data["skill_validations"])
                routes = data.get("routes", {})
                if "main" in routes:
                    self.main_model = routes["main"].get("model", self.main_model)
                b = data.get("budget", {})
                self.calls = b.get("calls", self.calls)
                self.tokens = b.get("tokens", self.tokens)
                self.cost_cny = b.get("cost_cny", self.cost_cny)
                self.is_cost_reliable = b.get("is_cost_reliable", self.is_cost_reliable)
                bg = data.get("background", {})
                self.active_tool_count = bg.get("active_tools_count", self.active_tool_count)
        elif kind == "turn_start":
            self.activity = "generating"
        elif kind == "turn_end":
            self.activity = "idle"
            self.is_cancelling = False
        elif kind == "tool_start":
            self.active_tool_count += 1
            if self.activity not in {"awaiting_approval", "cancelling"}:
                self.activity = "executing_tools"
        elif kind == "tool_end":
            self.active_tool_count = max(0, self.active_tool_count - 1)
            if self.active_tool_count == 0 and self.activity == "executing_tools":
                self.activity = "generating"
        elif kind == "compaction_start":
            self.is_compacting = True
        elif kind == "compaction_end":
            self.is_compacting = False
        elif kind == "skill_evolution_start":
            self.is_evolving = True
        elif kind == "skill_evolution_end":
            self.is_evolving = False
        elif kind == "skill_validation_queued":
            self.skill_validation_queued = True
            draft_id = str(data.get("draft_id") or "")
            if draft_id:
                self.skill_validations[draft_id] = {**data, "status": "queued"}
        elif kind == "skill_validation_started":
            self.skill_validation_running = True
            draft_id = str(data.get("draft_id") or "")
            if draft_id:
                self.skill_validations[draft_id] = {**data, "status": "running"}
        elif kind == "skill_validation_finished":
            draft_id = str(data.get("draft_id") or "")
            if draft_id:
                self.skill_validations[draft_id] = {**data, "status": "finished"}
            self.skill_validation_running = any(
                item.get("status") == "running" for item in self.skill_validations.values()
            )
            self.skill_validation_queued = any(
                item.get("status") == "queued" for item in self.skill_validations.values()
            )
        elif kind == "approval_requested":
            self.pending_approval = data
            self.activity = "awaiting_approval"
        elif kind == "approval_resolved":
            self.pending_approval = None
            if self.activity == "awaiting_approval":
                self.activity = "executing_tools"

    def record_input(self, text: str) -> None:
        """将非空用户输入指令追加至终端历史遍历栈 (Record Input to History Stack)。

        Args:
            text: 用户输入的指令文本。
        """
        cleaned = text.strip()
        if not cleaned:
            return
        if not self.input_history or self.input_history[-1] != cleaned:
            self.input_history.append(cleaned)
        self.history_index = -1
