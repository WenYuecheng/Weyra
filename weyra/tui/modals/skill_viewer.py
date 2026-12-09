"""已注册技能目录查看与版本回滚模态弹窗 (Skill Registry & Version Rollback Modal)。

【架构定位】
连接 EvolutionStore 演化存储，展示所有工作区与演化生成的技能，支持审查与版本安全回滚。
"""

from __future__ import annotations

from typing import Any
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Static

from weyra.presentation import strip_ansi

_STAGE_LABELS = {
    "pending": "待确认",
    "queued": "排队验证",
    "validating": "验证中",
    "approved_resumable": "待继续验证",
    "deferred_recoverable": "暂缓(可继续)",
    "failed": "未通过",
    "expired": "已过期",
    "published": "已发布",
    "rejected": "已拒绝",
    "archived": "已归档",
}


class SkillViewerModal(ModalScreen[tuple[str, str] | dict[str, Any] | None]):
    """技能目录查看、待学习建议管理与版本回滚模态对话框 (Skill Viewer & Rollback Modal Dialog)。"""

    BINDINGS = [
        Binding("escape", "close", "关闭", priority=True),
    ]

    def __init__(
        self,
        skills_data: list[dict[str, Any]],
        *,
        pending_drafts: list[dict[str, Any]] | None = None,
        permission_allowed: bool = True,
        no_color: bool = False,
        **kwargs,
    ) -> None:
        """初始化技能仓库与待学习建议管理模态弹窗。

        Args:
            skills_data: 技能描述字典列表，每项包含 `name`, `version`, `description`, `source`, `path` 等字段。
            pending_drafts: 可选待学习/待继续验证技能草稿摘要列表。
            permission_allowed: 当前权限模式是否允许修改技能（仅 acceptEdits/bypassPermissions 为 True）。
            no_color: 是否禁用 ANSI 颜色渲染。
            **kwargs: 传递给 `ModalScreen` 基类的布局参数。
        """
        super().__init__(**kwargs)
        self.skills_data = skills_data
        self.pending_drafts = list(pending_drafts or [])
        self.permission_allowed = permission_allowed
        self.no_color = no_color
        self._table = DataTable(cursor_type="row", id="skills-catalog-table")
        self._drafts_table = DataTable(cursor_type="row", id="pending-drafts-table")
        self._detail_static = Static("请在上方列表中选择技能查看详情", id="skill-detail")
        self._draft_detail_static = Static("", id="draft-detail")
        self._selected_skill: dict[str, Any] | None = None
        self._selected_draft: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        """构建技能查看器与待学习建议管理弹窗的组件树。"""
        with Vertical(classes="modal-dialog", id="skill-viewer-dialog"):
            if self.no_color:
                title = Text("[SKILLS] Registered & Evolvable Skills Catalog")
            else:
                title = Text.from_markup(
                    "[bold black on #34d399] ◆ EVOLVABLE SKILLS REGISTRY [/] [bold #34d399]› Catalog, Review & Rollback[/]"
                )
            yield Static(title, classes="modal-title")

            yield Static(
                Text(
                    f"待学习建议 ({len(self.pending_drafts)})",
                    style="" if self.no_color else "bold #fbbf24",
                ),
                id="pending-drafts-title",
            )
            if self.pending_drafts:
                yield self._drafts_table
                yield self._draft_detail_static
                with Horizontal(classes="modal-buttons", id="draft-action-buttons"):
                    yield Button("查看详情", id="btn-draft-inspect", variant="primary", disabled=True)
                    yield Button("继续验证", id="btn-draft-resume", variant="success", disabled=True)
                    yield Button("不学习", id="btn-draft-reject", variant="error", disabled=True)
            else:
                yield Static(
                    Text("当前没有待处理的技能学习建议。", style="" if self.no_color else "dim #94a3b8"),
                    id="pending-drafts-empty",
                )

            yield Static(
                Text("已注册技能目录", style="" if self.no_color else "bold #38bdf8"),
                id="skills-catalog-title",
            )
            yield self._table
            yield self._detail_static
            with Horizontal(classes="modal-buttons"):
                yield Button("↺ 回滚到此版本", id="btn-rollback", variant="warning", disabled=True)
                yield Button("关闭 (Esc)", id="btn-close")

    def on_mount(self) -> None:
        """界面挂载后的初始化回调：填充待学习建议表与已注册技能表。"""
        self._table.add_columns("技能名称", "版本", "描述", "来源")
        for s in self.skills_data:
            name = strip_ansi(str(s.get("name", "unknown")))
            ver = strip_ansi(str(s.get("version", "1.0.0")))
            desc = strip_ansi(str(s.get("description", "")))
            src = strip_ansi(str(s.get("source", "builtin")))
            self._table.add_row(name, ver, desc[:40], src, key=name)

        if self.pending_drafts:
            self._drafts_table.add_columns("技能", "阶段", "回放", "反馈摘要")
            for item in self.pending_drafts:
                did = str(item.get("draft_id") or "")
                skill = strip_ansi(str(item.get("skill_id") or item.get("name") or "unknown"))
                stage = str(item.get("stage") or "pending")
                stage_label = _STAGE_LABELS.get(stage, stage)
                replay_label = "完整" if item.get("replayable") else "需补充"
                fb = strip_ansi(str(item.get("feedback_summary") or item.get("status_message") or ""))
                self._drafts_table.add_row(skill, stage_label, replay_label, fb[:38], key=did)
            self._drafts_table.focus()
            self._select_draft(self.pending_drafts[0])
        else:
            self._table.focus()

    def _select_draft(self, draft: dict[str, Any]) -> None:
        self._selected_draft = draft
        allowed = set(draft.get("allowed_actions") or ())
        skill = strip_ansi(str(draft.get("skill_id") or draft.get("name") or "unknown"))
        stage = str(draft.get("stage") or "pending")
        stage_label = _STAGE_LABELS.get(stage, stage)
        msg = strip_ansi(str(draft.get("status_message") or draft.get("feedback_summary") or ""))

        t = Text()
        t.append(f"【{skill}】 ", style="" if self.no_color else "bold #00f2fe")
        t.append(f"阶段: {stage_label}\n", style="" if self.no_color else "bold #fbbf24")
        if msg:
            t.append(f"说明: {msg}\n")
        if not self.permission_allowed and ({"approve", "reject", "resume"} & allowed):
            t.append("提示: 当前为只读权限模式，仅可查看详情。", style="" if self.no_color else "dim #fbbf24")
        self._draft_detail_static.update(t)

        self.query_one("#btn-draft-inspect", Button).disabled = False
        self.query_one("#btn-draft-resume", Button).disabled = not (
            "resume" in allowed and self.permission_allowed
        )
        # P0-2: 仅允许对 pending 草稿（allowed_actions 含 reject）启用“不学习”按钮
        self.query_one("#btn-draft-reject", Button).disabled = not (
            "reject" in allowed and self.permission_allowed
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """响应技能表或待学习建议表的光标高亮切换事件。"""
        if not event.row_key or not event.row_key.value:
            return
        key = str(event.row_key.value)
        if event.data_table.id == "pending-drafts-table":
            matched_draft = next((d for d in self.pending_drafts if str(d.get("draft_id")) == key), None)
            if matched_draft:
                self._select_draft(matched_draft)
            return

        matched = next((s for s in self.skills_data if s.get("name") == key), None)
        if matched:
            self._selected_skill = matched
            t = Text()
            if self.no_color:
                t.append(f"【{matched.get('name')}】 版本: {matched.get('version')}\n")
                t.append(f"描述: {matched.get('description')}\n")
                t.append(f"来源: {matched.get('source')} | 路径: {matched.get('path', '内置')}\n")
            else:
                t.append(f"【{matched.get('name')}】 ", style="bold #00f2fe")
                t.append(f"版本: {matched.get('version')}\n", style="bold #34d399")
                t.append(f"描述: {matched.get('description')}\n", style="#38bdf8")
                t.append(f"来源: {matched.get('source')} | 路径: {matched.get('path', '内置')}\n", style="dim #64748b")
            self._detail_static.update(t)
            btn = self.query_one("#btn-rollback", Button)
            btn.disabled = False

    def action_close(self) -> None:
        """执行关闭弹窗动作。"""
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """分发回滚、待学习建议操作与关闭按钮事件。"""
        bid = event.button.id or ""
        if bid == "btn-rollback" and self._selected_skill:
            name = self._selected_skill.get("name", "")
            ver = self._selected_skill.get("version", "")
            self.dismiss((name, ver))
        elif bid == "btn-draft-inspect" and self._selected_draft:
            self.dismiss({"action": "inspect", "draft_id": str(self._selected_draft.get("draft_id") or "")})
        elif bid == "btn-draft-resume" and self._selected_draft:
            self.dismiss({"action": "resume", "draft_id": str(self._selected_draft.get("draft_id") or "")})
        elif bid == "btn-draft-reject" and self._selected_draft:
            self.dismiss({"action": "reject", "draft_id": str(self._selected_draft.get("draft_id") or "")})
        else:
            self.action_close()
