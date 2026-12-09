"""技能学习建议卡片与隔离验证报告卡片组件 (Skill Suggestion & Validation Cards)。

【架构定位】
挂载于 ChatView 主消息流中的非阻塞交互卡片：
1. `SkillSuggestionCard`: 在后台技能演化生成待审草稿时温和提示，绝不抢占输入框焦点或干扰工具权限弹窗；
2. `SkillValidationCard`: 实时展示技能验证排队、运行（不确定进度）及终态中文摘要，支持展开新旧技能逐题对照表。

【安全与展示原则】
- 所有来自用户反馈、模型原因或用例标识的文本均经 `strip_ansi` 清洗，并通过 `rich.text.Text` 纯文本追加渲染，
  彻底杜绝 ANSI 注入或 Rich 标记注入；
- 绝不暴露独立验证题标准答案、输入原文或裁判原始长文本。
"""

from __future__ import annotations

from typing import Any

from rich import box
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Collapsible, Static

from weyra.presentation import format_skill_evolution_reason, strip_ansi


def _safe(text: Any, *, limit: int = 240) -> str:
    cleaned = strip_ansi(str(text or "")).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


class SkillSuggestionCard(Vertical):
    """非阻塞技能学习建议卡片（不抢占焦点，支持查看修改或稍后处理）。"""

    def __init__(self, payload: dict[str, Any], *, no_color: bool = False, **kwargs) -> None:
        """初始化技能学习建议卡片。

        Args:
            payload: `skill_review_available` 轻量脱敏事件载荷。
            no_color: 是否禁用 ANSI 彩色输出。
        """
        super().__init__(**kwargs)
        self.payload = dict(payload)
        self.draft_id = str(payload.get("draft_id") or "")
        self.skill_id = _safe(payload.get("skill_id") or payload.get("name") or "unknown", limit=80)
        self.no_color = no_color
        self._deferred = False
        self._header_static = Static(self._render_header(), classes="skill-card-header")
        self._body_static = Static(self._render_body(), classes="skill-card-body")
        self.open_button = Button("查看修改", classes="skill-review-open", variant="primary")
        self.defer_button = Button("稍后处理", classes="skill-review-defer")

    def _render_header(self) -> Text:
        is_create = bool(self.payload.get("is_create"))
        verb = "建议创建新技能" if is_create else "建议改进技能"
        t = Text()
        if self.no_color:
            t.append(f"[学习建议] AI {verb}：{self.skill_id}")
        else:
            t.append(" 💡 学习建议 ", style="bold #0b0f19 on #34d399")
            t.append(f" AI {verb}：", style="bold #f8fafc")
            t.append(self.skill_id, style="bold #00f2fe")
        return t

    def _render_body(self) -> Text:
        t = Text()
        if self._deferred:
            msg = "已暂存，可随时按 F3 或输入 /skills 打开技能面板继续处理。"
            t.append(msg, style="" if self.no_color else "dim #94a3b8")
            return t

        feedback = _safe(self.payload.get("feedback_summary"), limit=180)
        reasoning = _safe(self.payload.get("reasoning"), limit=180)
        if feedback:
            t.append("触发反馈：", style="" if self.no_color else "bold #fbbf24")
            t.append(feedback + "\n")
        if reasoning:
            t.append("改进说明：", style="" if self.no_color else "bold #38bdf8")
            t.append(reasoning + "\n")

        tags: list[str] = []
        if not self.payload.get("replayable", True):
            tags.append("需补充复现条件")
        if self.payload.get("has_suggested_acceptance"):
            tags.append("含 AI 预填验收建议（待确认）")
        if tags:
            t.append("提示：" + " · ".join(tags), style="" if self.no_color else "dim #c084fc")
        return t

    def compose(self) -> ComposeResult:
        """组合非阻塞建议卡片的内容与操作按钮。"""
        yield self._header_static
        yield self._body_static
        with Horizontal(classes="skill-card-actions"):
            yield self.open_button
            yield self.defer_button

    def mark_deferred(self) -> None:
        """本地标记为稍后处理（不修改后端草稿状态，草稿仍保持 pending）。"""
        self._deferred = True
        self._body_static.update(self._render_body())
        self.defer_button.display = False

    def mark_resolved(self, note: str) -> None:
        """在审批或拒绝完成后更新卡片状态文案。"""
        safe_note = _safe(note, limit=200)
        t = Text(safe_note, style="" if self.no_color else "dim #94a3b8")
        self._body_static.update(t)
        self.open_button.display = False
        self.defer_button.display = False


class SkillValidationCard(Vertical):
    """技能隔离验证状态与可展开逐题证据卡片。"""

    def __init__(
        self,
        draft_id: str,
        stage: str,
        payload: dict[str, Any],
        *,
        no_color: bool = False,
        **kwargs,
    ) -> None:
        """初始化技能验证卡片。

        Args:
            draft_id: 关联草稿 ID。
            stage: 展示阶段（"queued"、"running" 或 "finished"）。
            payload: 验证事件载荷字典。
            no_color: 是否禁用 ANSI 彩色输出。
        """
        super().__init__(**kwargs)
        self.draft_id = str(draft_id)
        self.skill_id = _safe(payload.get("skill_id") or payload.get("name") or "unknown", limit=80)
        self.stage = stage
        self.payload = dict(payload)
        self.no_color = no_color
        self._header_static = Static("", classes="skill-card-header")
        self._summary_static = Static("", classes="skill-card-body")
        self._evidence_static = Static("", classes="skill-evidence-table")
        self._evidence_box = Collapsible(
            self._evidence_static,
            title="查看详细验证证据（新旧技能逐题对照）",
            collapsed=True,
            classes="skill-evidence-collapsible",
        )
        self.cancel_button = Button("取消验证", classes="skill-validation-cancel", variant="warning")
        self.resume_button = Button("继续验证", classes="skill-validation-resume", variant="primary")
        self._refresh_visuals()

    def compose(self) -> ComposeResult:
        """组合验证卡片头部、摘要、操作按钮与可展开逐题证据面板。"""
        yield self._header_static
        yield self._summary_static
        yield self._evidence_box
        with Horizontal(classes="skill-card-actions"):
            yield self.cancel_button
            yield self.resume_button

    def update_state(self, stage: str, payload: dict[str, Any]) -> None:
        """原地刷新验证卡片阶段与终态逐题证据表。"""
        self.stage = stage
        self.payload = dict(payload)
        if payload.get("skill_id") or payload.get("name"):
            self.skill_id = _safe(payload.get("skill_id") or payload.get("name"), limit=80)
        self._refresh_visuals()

    def _refresh_visuals(self) -> None:
        self.remove_class("queued", "running", "updated", "failed", "deferred")
        if self.stage == "queued":
            self.add_class("queued")
            header = self._make_badge("⏳ 验证排队", "#fbbf24", f"技能：{self.skill_id}")
            summary = Text("已排入验证队列，等待当前对话完成后自动启动隔离验证（不阻断当前输入）。")
            self._evidence_box.display = False
            self.cancel_button.display = True
            self.resume_button.display = False
        elif self.stage == "running":
            self.add_class("running")
            header = self._make_badge("🧪 验证中", "#c084fc", f"正在隔离沙箱中验证技能改进：{self.skill_id}")
            summary = Text(
                "系统正在使用独立会话与维护预算对比旧技能与候选技能（当前进度不确定，可继续正常对话）。"
            )
            self._evidence_box.display = False
            self.cancel_button.display = True
            self.resume_button.display = False
        else:
            outcome = str(self.payload.get("status") or self.payload.get("outcome_status") or "deferred")
            reason = str(self.payload.get("reason") or "")
            user_msg = _safe(
                self.payload.get("user_message") or format_skill_evolution_reason(reason, status=outcome),
                limit=260,
            )
            if outcome == "updated":
                self.add_class("updated")
                ver = _safe(self.payload.get("version") or "", limit=32)
                base_ver = _safe(self.payload.get("base_version") or "", limit=32)
                ver_label = f" ({base_ver} → {ver})" if base_ver and ver else (f" (v{ver})" if ver else "")
                header = self._make_badge("✅ 技能已更新", "#10b981", f"{self.skill_id}{ver_label}")
                self.resume_button.display = False
            elif outcome in {"deferred", "interrupted"}:
                self.add_class("deferred")
                header = self._make_badge("⏸ 验证暂缓", "#fbbf24", f"{self.skill_id}（原技能保持不变）")
                self.resume_button.display = reason not in {
                    "baseline_drifted",
                    "approved_case_drifted",
                    "scoring_config_drifted",
                }
            else:
                self.add_class("failed")
                header = self._make_badge("✖ 未通过验证", "#f43f5e", f"{self.skill_id}（原技能保持不变）")
                self.resume_button.display = False

            summary = self._render_finished_summary(user_msg)
            case_rows = self.payload.get("case_rows")
            if isinstance(case_rows, list) and case_rows:
                self._evidence_static.update(self._build_evidence_table(case_rows))
                self._evidence_box.display = True
            else:
                self._evidence_box.display = False
            self.cancel_button.display = False

        self._header_static.update(header)
        self._summary_static.update(summary)

    def _make_badge(self, badge: str, bg_color: str, tail: str) -> Text:
        t = Text()
        if self.no_color:
            t.append(f"[{badge}] {tail}")
        else:
            fg = "#ffffff" if bg_color == "#f43f5e" else "#0b0f19"
            t.append(f" {badge} ", style=f"bold {fg} on {bg_color}")
            t.append(" " + tail, style="bold #f8fafc")
        return t

    def _render_finished_summary(self, user_msg: str) -> Text:
        t = Text()
        t.append("结论：", style="" if self.no_color else "bold #38bdf8")
        t.append(user_msg + "\n")

        repair = self.payload.get("current_repair_passed")
        repair_text = "通过（旧失败 → 新通过）" if repair is True else ("未通过" if repair is False else "—")
        hist_total = int(self.payload.get("history_regression_count") or 0)
        hist_pass = int(self.payload.get("history_regression_passed") or 0)
        hist_text = f"通过 {hist_pass}/{hist_total}" if hist_total > 0 else "无历史回归题"
        val_text = _safe(
            self.payload.get("validation_summary_text")
            or ("无独立验证题" if not self.payload.get("has_validation_cases") else ""),
            limit=80,
        )

        t.append(f"本次修复：{repair_text}  |  历史回归：{hist_text}  |  独立验证：{val_text}")
        mode = _safe(self.payload.get("evolution_mode") or "", limit=32)
        if mode:
            t.append(f"\n验证模式：{mode}", style="" if self.no_color else "dim #94a3b8")
        return t

    def _build_evidence_table(self, case_rows: list[dict[str, Any]]) -> Table:
        table = Table(
            box=box.SIMPLE_HEAD if self.no_color else box.ROUNDED,
            expand=True,
            show_edge=not self.no_color,
        )
        table.add_column("类别", no_wrap=True)
        table.add_column("用例 ID", overflow="fold")
        table.add_column("旧技能", no_wrap=True)
        table.add_column("候选技能", no_wrap=True)
        table.add_column("硬失败", no_wrap=True)

        def _fmt_pass(val: Any) -> Text:
            if val is True:
                return Text("通过", style="" if self.no_color else "bold #34d399")
            if val is False:
                return Text("未通过", style="" if self.no_color else "bold #f43f5e")
            return Text("—", style="" if self.no_color else "dim #64748b")

        for row in case_rows:
            if not isinstance(row, dict):
                continue
            cat = _safe(row.get("category") or "", limit=24)
            cid = _safe(row.get("id") or "", limit=64)
            old_hf = int(row.get("old_hard_failures") or 0)
            cand_hf = int(row.get("candidate_hard_failures") or 0)
            table.add_row(
                cat,
                cid,
                _fmt_pass(row.get("old_passed")),
                _fmt_pass(row.get("candidate_passed")),
                f"{old_hf} → {cand_hf}",
            )
        return table
