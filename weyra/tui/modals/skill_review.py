"""技能演化可视化审批模态弹窗 (Interactive Skill Evolution Review Modal)。

【架构定位】
面向普通用户的极简通俗中文审批弹窗，封装后端草稿审阅、回放重建表单、四种互斥验收方式选择、
预计验证范围预览与分阶段按钮控制（pending / approved_resumable / validating / failed / expired）。

【核心安全不变量】
- P0-2：已审批/失败/过期草稿绝不展示“不学习”按钮；仅 pending 草稿允许确认或拒绝；
- P0-3：绝不暴露独立 `deterministic_only` 开关，严格通过四种互斥验收模式构造参数；
- P0-4：同时提示“当前新增题需要裁判”与“清单历史题/验证题需要裁判”；
- P1-7：提交确认时自动回传打开弹窗时绑定的 `review_snapshot`（OCC 防过期）；
- Esc 键始终等同于“稍后处理”（返回 None），绝不误触发拒绝或确认；
- 所有外部文本均经 `strip_ansi` 清洗并使用 `rich.text.Text` 纯文本构造，防 Rich/ANSI 注入。
"""

from __future__ import annotations

import json
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Input,
    RadioButton,
    RadioSet,
    Static,
    TextArea,
)

from weyra.presentation import format_skill_evolution_reason, strip_ansi

_ACCEPTANCE_MODES = (
    ("criteria", "按要求检查（自然语言清单，适合开放式文本/规范）"),
    ("expected_artifacts", "检查固定文件答案（零裁判，精确文件比对）"),
    ("expected_semantic_artifacts", "检查 JSON 关键字段（零裁判，语义子集）"),
    ("rubric", "按综合要求检查（自由文本评判标准）"),
)


def _safe(text: Any, *, limit: int = 4000) -> str:
    cleaned = strip_ansi(str(text or ""))
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


class _ReconstructionFileRow(Vertical):
    """回放重建表单中的单条输入文件行（路径、内容、允许修改勾选与删除按钮）。"""

    def __init__(self, row_index: int, *, path: str = "", content: str = "", writable: bool = False) -> None:
        super().__init__(classes="reconstruct-file-row")
        self.row_index = row_index
        self.path_input = Input(value=path, placeholder="相对路径，如 data.txt", classes="reconstruct-file-path")
        self.content_area = TextArea(content, classes="reconstruct-file-content")
        self.writable_box = Checkbox("允许修改此文件", value=writable, classes="reconstruct-file-writable")
        self.remove_btn = Button("删除文件", classes="btn-remove-reconstruct-file", variant="error")

    def compose(self) -> ComposeResult:
        with Horizontal(classes="reconstruct-file-header"):
            yield self.path_input
            yield self.writable_box
            yield self.remove_btn
        yield self.content_area


class SkillReviewModal(ModalScreen[dict[str, Any] | None]):
    """通俗中文技能演化审批弹窗（支持 Diff、预填建议、预计范围与回放重建）。"""

    BINDINGS = [
        Binding("escape", "defer", "稍后处理", priority=True),
    ]

    def __init__(
        self,
        draft_detail: dict[str, Any],
        *,
        no_color: bool = False,
        **kwargs,
    ) -> None:
        """初始化技能演化审批弹窗。

        Args:
            draft_detail: `WeyraAppService.get_skill_draft()` 返回的只读详情字典。
            no_color: 是否禁用 ANSI 彩色样式。
        """
        super().__init__(**kwargs)
        self.draft_detail = dict(draft_detail)
        self.draft_id = str(draft_detail.get("draft_id") or "")
        self.skill_id = _safe(draft_detail.get("skill_id") or draft_detail.get("name") or "unknown", limit=80)
        self.stage = str(draft_detail.get("stage") or "pending")
        self.allowed_actions = list(draft_detail.get("allowed_actions") or ())
        self.permission_allowed = bool(draft_detail.get("permission_allowed", False))
        self.no_color = no_color

        self._needs_reconstruction = (
            self.stage == "pending"
            and not bool(draft_detail.get("replayable", False))
            and str(draft_detail.get("replay_kind") or "") != "reconstructed"
        )
        self._file_row_counter = 0
        self._selected_mode = self._initial_acceptance_mode()

        self._judge_warning = Static("", id="judge-warning")
        self._error_banner = Static("", id="skill-review-error")

    def _initial_acceptance_mode(self) -> str:
        suggested = self.draft_detail.get("suggested_acceptance")
        if isinstance(suggested, dict) and suggested.get("kind") in {m for m, _ in _ACCEPTANCE_MODES}:
            return str(suggested["kind"])
        written = self.draft_detail.get("written_paths") or []
        if written:
            return "expected_artifacts"
        return "criteria"

    def _render_title(self) -> Text:
        is_create = bool(self.draft_detail.get("is_create"))
        verb = "新技能审阅" if is_create else "技能学习审阅"
        t = Text()
        if self.no_color:
            t.append(f"[{verb}] {self.skill_id} ({self.stage})")
        else:
            t.append(f" 🧬 {verb} ", style="bold #0b0f19 on #00f2fe")
            t.append(f" {self.skill_id} ", style="bold #f8fafc")
            t.append(f"· 阶段: {self.stage}", style="dim #94a3b8")
        return t

    def _render_why_section(self) -> Text:
        t = Text()
        t.append("1. 为什么学习？\n", style="" if self.no_color else "bold #fbbf24")
        feedback = _safe(self.draft_detail.get("feedback_summary"), limit=600)
        reasoning = _safe(self.draft_detail.get("reasoning"), limit=600)
        if feedback:
            t.append("用户反馈：", style="" if self.no_color else "bold #38bdf8")
            t.append(feedback + "\n")
        if reasoning:
            t.append("系统分析：", style="" if self.no_color else "bold #38bdf8")
            t.append(reasoning + "\n")
        if not feedback and not reasoning:
            t.append("本次候选由后台技能维护生成。\n", style="" if self.no_color else "dim #94a3b8")
        return t

    def _render_diff_section(self) -> Text:
        t = Text()
        t.append("2. 将学习什么？\n", style="" if self.no_color else "bold #fbbf24")
        if self.draft_detail.get("baseline_drifted"):
            t.append(
                "⚠ 原技能已经变化，当前候选已过期，无法直接发布。\n",
                style="" if self.no_color else "bold #f43f5e",
            )
            return t
        if self.draft_detail.get("candidate_error") or self.draft_detail.get("proposal_error"):
            err = _safe(self.draft_detail.get("candidate_error") or self.draft_detail.get("proposal_error"), limit=300)
            t.append(f"⚠ 候选校验失败：{err}\n", style="" if self.no_color else "bold #f43f5e")
            return t

        if self.draft_detail.get("is_create"):
            t.append(f"新建技能：{self.skill_id}\n", style="" if self.no_color else "bold #34d399")
            desc = _safe(self.draft_detail.get("candidate_description"), limit=300)
            when = _safe(self.draft_detail.get("candidate_when_to_use"), limit=300)
            body = _safe(self.draft_detail.get("candidate_body"), limit=3000)
            if desc:
                t.append(f"描述：{desc}\n")
            if when:
                t.append(f"适用场景：{when}\n")
            t.append("--- 新技能正文 ---\n", style="" if self.no_color else "dim #94a3b8")
            t.append(body + "\n", style="" if self.no_color else "#34d399")
            return t

        meta_changes = self.draft_detail.get("metadata_changes") or []
        for change in meta_changes:
            t.append("• " + _safe(change, limit=300) + "\n", style="" if self.no_color else "#c084fc")

        diff_text = self.draft_detail.get("diff")
        if isinstance(diff_text, str) and diff_text.strip():
            for line in strip_ansi(diff_text).splitlines():
                if self.no_color:
                    t.append(line + "\n")
                elif line.startswith("+++") or line.startswith("---"):
                    t.append(line + "\n", style="bold #94a3b8")
                elif line.startswith("@@"):
                    t.append(line + "\n", style="bold #38bdf8")
                elif line.startswith("+"):
                    t.append(line + "\n", style="bold #34d399")
                elif line.startswith("-"):
                    t.append(line + "\n", style="bold #f43f5e")
                else:
                    t.append(line + "\n", style="dim #cbd5e1")
        else:
            t.append("（正文无文本差异）\n", style="" if self.no_color else "dim #94a3b8")
        return t

    def _render_scope_section(self) -> Text:
        scope = self.draft_detail.get("validation_scope") or {}
        t = Text()
        t.append("3. 预计验证范围（只读预览）\n", style="" if self.no_color else "bold #fbbf24")
        cur = int(scope.get("current_repair_count", 1) or 1)
        hist = int(scope.get("historical_development_count", 0) or 0)
        val = int(scope.get("independent_validation_count", 0) or 0)
        aff = int(scope.get("independent_affected_count", 0) or 0)
        prot = int(scope.get("independent_protected_count", 0) or 0)
        mode = _safe(scope.get("evolution_mode") or self.draft_detail.get("evolution_mode") or "maintenance", limit=32)
        token_limit = int(scope.get("token_limit", 20000) or 20000)

        val_desc = f"{val} 道（受影响 {aff} / 受保护 {prot}）" if val > 0 else "0 道（无独立验证题）"
        t.append(
            f"本次修复：{cur} 道开发集回放题  |  同技能历史回归：{hist} 道  |  独立验证题：{val_desc}\n"
        )
        t.append(f"演化模式：{mode}  |  隔离验证预算上限：{token_limit:,} tokens\n")
        blocked = _safe(scope.get("blocked_reason") or "", limit=240)
        if blocked:
            friendly = format_skill_evolution_reason(blocked, status="deferred")
            t.append(f"⚠ 当前清单提示：{friendly}\n", style="" if self.no_color else "bold #f43f5e")
        t.append(
            "注：以上为当前清单预计范围，实际执行以启动验证时冻结的验证窗口为准。\n",
            style="" if self.no_color else "dim #94a3b8",
        )
        return t

    def _render_advanced_details(self) -> Text:
        snap = self.draft_detail.get("review_snapshot") or {}
        t = Text()
        t.append(f"draft_id: {_safe(self.draft_id, limit=80)}\n")
        t.append(f"evolution_mode: {_safe(self.draft_detail.get('evolution_mode'), limit=40)}\n")
        t.append(f"split: {_safe(self.draft_detail.get('case_split') or 'development', limit=32)} | ")
        t.append(f"role: {_safe(self.draft_detail.get('case_role') or 'affected', limit=32)}\n")
        t.append(f"candidate_bytes_hash: {_safe(snap.get('candidate_bytes_hash'), limit=80)}\n")
        t.append(f"manifest_path: {_safe(self.draft_detail.get('manifest_path'), limit=240)}\n")
        prompt = _safe(self.draft_detail.get("captured_prompt"), limit=500)
        if prompt:
            t.append(f"原始任务摘要：{prompt}\n")
        files = self.draft_detail.get("captured_files") or {}
        if isinstance(files, dict) and files:
            t.append("捕获的输入文件：" + ", ".join(_safe(k, limit=80) for k in sorted(files)) + "\n")
        return t

    def _initial_prefill_values(self) -> tuple[str, str, str, str, str, str]:
        """Return (criteria_text, art_path, art_content, sem_path, sem_json, rubric_text)."""
        suggested = self.draft_detail.get("suggested_acceptance")
        written = list(self.draft_detail.get("written_paths") or ())
        default_path = _safe(written[0], limit=120) if written else ""

        criteria_text = ""
        art_path = default_path
        art_content = ""
        sem_path = default_path
        sem_json = ""
        rubric_text = ""

        if isinstance(suggested, dict):
            kind = suggested.get("kind")
            if kind == "criteria" and isinstance(suggested.get("criteria"), list):
                criteria_text = "\n".join(_safe(c, limit=200) for c in suggested["criteria"])
            elif kind == "rubric" and isinstance(suggested.get("rubric"), str):
                rubric_text = _safe(suggested["rubric"], limit=2000)
            elif kind == "expected_artifacts" and isinstance(suggested.get("expected_artifacts"), dict):
                first_k = next(iter(suggested["expected_artifacts"]), "")
                if first_k:
                    art_path = _safe(first_k, limit=120)
                    art_content = _safe(suggested["expected_artifacts"][first_k], limit=4000)
            elif kind == "expected_semantic_artifacts" and isinstance(
                suggested.get("expected_semantic_artifacts"), dict
            ):
                first_k = next(iter(suggested["expected_semantic_artifacts"]), "")
                if first_k:
                    sem_path = _safe(first_k, limit=120)
                    sem_json = json.dumps(
                        suggested["expected_semantic_artifacts"][first_k],
                        ensure_ascii=False,
                        indent=2,
                    )
        return criteria_text, art_path, art_content, sem_path, sem_json, rubric_text

    def compose(self) -> ComposeResult:
        """构建技能审阅弹窗布局树。"""
        criteria_text, art_path, art_content, sem_path, sem_json, rubric_text = self._initial_prefill_values()

        with Vertical(classes="modal-dialog", id="skill-review-dialog"):
            yield Static(self._render_title(), classes="modal-title")

            if not self.permission_allowed and self.stage in {
                "pending",
                "approved_resumable",
                "deferred_recoverable",
            }:
                perm = _safe(self.draft_detail.get("permission_mode") or "default", limit=40)
                warn = Text(
                    f"🔒 当前权限模式为 {perm}（只读），无法确认学习、拒绝草稿或启动验证；请切换至 acceptEdits 模式。",
                    style="" if self.no_color else "bold #fbbf24",
                )
                yield Static(warn, id="permission-readonly-banner")

            with VerticalScroll(id="skill-review-scroll"):
                yield Static(self._render_why_section(), id="skill-review-why")
                yield Static(self._render_diff_section(), id="skill-review-diff")
                yield Static(self._render_scope_section(), id="skill-review-scope")

                if self.stage != "pending":
                    status_msg = _safe(self.draft_detail.get("status_message") or "", limit=300)
                    if status_msg:
                        yield Static(
                            Text(
                                f"当前状态：{status_msg}",
                                style="" if self.no_color else "bold #38bdf8",
                            ),
                            id="skill-review-status-note",
                        )

                if self._needs_reconstruction:
                    reason = _safe(self.draft_detail.get("replay_reason") or "incomplete_replay_snapshot", limit=160)
                    with Vertical(id="reconstruction-section"):
                        yield Static(
                            Text(
                                f"4. 回放补充表单（原轮次不可自动回放：{reason}）\n"
                                "请提供独立可复现任务描述；如需固定输入文件，可点击下方按钮手动添加（留空表示无输入文件）。",
                                style="" if self.no_color else "bold #c084fc",
                            )
                        )
                        yield Input(
                            value=_safe(self.draft_detail.get("captured_prompt"), limit=400),
                            placeholder="输入独立复现任务提示词（必填）",
                            id="reconstruct-prompt",
                        )
                        yield Vertical(id="reconstruct-files-container")
                        yield Button("+ 添加输入文件", id="btn-add-file")

                if self.stage == "pending" and not self.draft_detail.get("baseline_drifted"):
                    with Vertical(id="acceptance-section"):
                        header_num = "5" if self._needs_reconstruction else "4"
                        yield Static(
                            Text(
                                f"{header_num}. 怎样算学习成功？（四选一，互斥验收标准）",
                                style="" if self.no_color else "bold #fbbf24",
                            )
                        )
                        if self.draft_detail.get("suggested_acceptance") is not None:
                            yield Static(
                                Text(
                                    "⚠ 以下内容由 AI 预填建议，尚未确认 — 请核对或修改后再确认学习。",
                                    style="" if self.no_color else "bold #c084fc",
                                ),
                                id="suggested-acceptance-banner",
                            )
                        elif self.draft_detail.get("suggestion_warning"):
                            yield Static(
                                Text(
                                    "提示：" + _safe(self.draft_detail.get("suggestion_warning"), limit=200),
                                    style="" if self.no_color else "dim #fbbf24",
                                ),
                                id="suggested-acceptance-warning",
                            )

                        with RadioSet(id="acceptance-mode-set"):
                            for mode_key, label in _ACCEPTANCE_MODES:
                                yield RadioButton(
                                    label,
                                    value=(mode_key == self._selected_mode),
                                    id=f"mode-{mode_key}",
                                )

                        with Vertical(id="pane-criteria"):
                            yield Static("每行填写 1 条检查要求（1～8 条）：")
                            yield TextArea(criteria_text, id="input-criteria")

                        with Vertical(id="pane-expected_artifacts"):
                            yield Static("期望输出文件相对路径与完整期望内容：")
                            yield Input(
                                value=art_path,
                                placeholder="输出文件相对路径，如 summary.txt",
                                id="input-artifact-path",
                            )
                            yield TextArea(art_content, id="input-artifact-content")

                        with Vertical(id="pane-expected_semantic_artifacts"):
                            yield Static("期望 JSON 文件相对路径与必须满足的 JSON 关键字段子集：")
                            yield Input(
                                value=sem_path,
                                placeholder="输出 JSON 路径，如 result.json",
                                id="input-semantic-path",
                            )
                            yield TextArea(sem_json, id="input-semantic-json")

                        with Vertical(id="pane-rubric"):
                            yield Static("自由文本综合验收要求：")
                            yield TextArea(rubric_text, id="input-rubric")

                        yield self._judge_warning

                with Collapsible(title="高级详情（完整上下文与底层参数）", collapsed=True, id="advanced-details"):
                    yield Static(self._render_advanced_details())

            yield self._error_banner

            with Horizontal(classes="modal-buttons"):
                if self.stage == "pending":
                    can_confirm = (
                        self.permission_allowed
                        and not self.draft_detail.get("baseline_drifted")
                        and bool(self.draft_detail.get("has_prepared_candidate"))
                        and not self.draft_detail.get("candidate_error")
                        and not self.draft_detail.get("proposal_error")
                    )
                    yield Button(
                        "✔ 确认学习并验证",
                        id="btn-skill-confirm",
                        variant="success",
                        disabled=not can_confirm,
                    )
                    yield Button(
                        "✖ 不学习",
                        id="btn-skill-reject",
                        variant="error",
                        disabled=not self.permission_allowed,
                    )
                    yield Button("稍后处理 (Esc)", id="btn-skill-defer")
                elif self.stage in {"approved_resumable", "deferred_recoverable"}:
                    yield Button(
                        "▶ 继续验证",
                        id="btn-skill-resume",
                        variant="success",
                        disabled=not self.permission_allowed,
                    )
                    yield Button("稍后处理 (Esc)", id="btn-skill-defer")
                elif self.stage in {"queued", "validating"}:
                    yield Button("⏹ 取消本次验证", id="btn-skill-cancel-val", variant="warning")
                    yield Button("关闭 (Esc)", id="btn-skill-defer")
                else:
                    if "reject" in self.allowed_actions:
                        yield Button(
                            "✖ 不学习",
                            id="btn-skill-reject",
                            variant="error",
                            disabled=not self.permission_allowed,
                        )
                    yield Button("关闭 (Esc)", id="btn-skill-defer")

    def on_mount(self) -> None:
        """挂载后同步当前选中的验收模式输入面板与裁判可用性提示。"""
        if self.stage == "pending" and not self.draft_detail.get("baseline_drifted"):
            self._sync_acceptance_panes()
            self._update_judge_warning()

    def _sync_acceptance_panes(self) -> None:
        for mode_key, _ in _ACCEPTANCE_MODES:
            pane = self.query_one(f"#pane-{mode_key}", Vertical)
            pane.display = (mode_key == self._selected_mode)

    def _update_judge_warning(self) -> None:
        judge_info = self.draft_detail.get("judge_info") or {}
        has_judge = bool(judge_info.get("has_skill_judge", False))
        manifest_needs = bool(judge_info.get("manifest_needs_judge", False))
        new_needs = self._selected_mode in {"criteria", "rubric"}

        if has_judge:
            self._judge_warning.update("")
            self._judge_warning.display = False
            return

        reasons: list[str] = []
        if new_needs:
            reasons.append("当前选择的验收方式需要独立的 [routes.skill_judge] 裁判路由")
        if manifest_needs:
            reasons.append("当前验证清单中的历史/验证题需要独立的 [routes.skill_judge] 裁判路由")

        if reasons:
            msg = "⚠ 未配置独立的 skill_judge 路由：" + "；".join(reasons) + "。请配置后再确认，或检查清单设置。"
            self._judge_warning.update(Text(msg, style="" if self.no_color else "bold #f43f5e"))
            self._judge_warning.display = True
        else:
            self._judge_warning.update("")
            self._judge_warning.display = False

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        """响应四种互斥验收方式的切换。"""
        if event.radio_set.id == "acceptance-mode-set" and event.pressed and event.pressed.id:
            mode = event.pressed.id.removeprefix("mode-")
            if mode in {m for m, _ in _ACCEPTANCE_MODES}:
                self._selected_mode = mode
                self._sync_acceptance_panes()
                self._update_judge_warning()

    def _show_error(self, message: str) -> None:
        self._error_banner.update(
            Text("⚠ " + _safe(message, limit=300), style="" if self.no_color else "bold #f43f5e")
        )

    def _collect_reconstruction(self) -> tuple[dict[str, Any] | None, str | None]:
        if not self._needs_reconstruction:
            return None, None
        prompt = self.query_one("#reconstruct-prompt", Input).value.strip()
        if not prompt:
            return None, "请填写独立可复现任务描述后再确认。"
        container = self.query_one("#reconstruct-files-container", Vertical)
        files: dict[str, str] = {}
        writable: list[str] = []
        for row in container.query(_ReconstructionFileRow):
            rel = row.path_input.value.strip()
            content = row.content_area.text
            if not rel:
                return None, "已添加的输入文件缺少相对路径，请补充或删除空行。"
            if rel in files:
                return None, f"输入文件路径重复：{rel}"
            files[rel] = content
            if row.writable_box.value:
                writable.append(rel)
        return {
            "prompt": prompt,
            "files": files,
            "writable_input_paths": writable,
        }, None

    def _collect_acceptance(self) -> tuple[dict[str, Any] | None, str | None]:
        mode = self._selected_mode
        if mode == "criteria":
            raw = self.query_one("#input-criteria", TextArea).text
            items = [line.strip() for line in raw.splitlines() if line.strip()]
            if not items:
                return None, "请至少填写 1 条明确的检查要求。"
            return {"acceptance_mode": "criteria", "criteria": items}, None

        if mode == "rubric":
            rubric = self.query_one("#input-rubric", TextArea).text.strip()
            if not rubric:
                return None, "请填写综合验收要求。"
            return {"acceptance_mode": "rubric", "rubric": rubric}, None

        if mode == "expected_artifacts":
            rel = self.query_one("#input-artifact-path", Input).value.strip()
            content = self.query_one("#input-artifact-content", TextArea).text
            if not rel:
                return None, "请填写期望输出文件的相对路径。"
            if not content:
                return None, "请填写期望输出文件的完整内容。"
            return {
                "acceptance_mode": "expected_artifacts",
                "expected_artifacts": {rel: content},
            }, None

        if mode == "expected_semantic_artifacts":
            rel = self.query_one("#input-semantic-path", Input).value.strip()
            raw_json = self.query_one("#input-semantic-json", TextArea).text.strip()
            if not rel:
                return None, "请填写期望 JSON 文件的相对路径。"
            if not raw_json:
                return None, "请填写 JSON 关键字段检查规则。"
            try:
                parsed = json.loads(raw_json)
            except ValueError as err:
                return None, f"JSON 规则解析失败：{err}"
            if not isinstance(parsed, dict) or not parsed:
                return None, "JSON 语义规则必须是非空 JSON 对象。"
            return {
                "acceptance_mode": "expected_semantic_artifacts",
                "expected_semantic_artifacts": {rel: parsed},
            }, None

        return None, "请选择有效的验收方式。"

    def action_defer(self) -> None:
        """稍后处理并关闭弹窗（Esc 默认动作，保持草稿原状态不变）。"""
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """响应弹窗内的各类交互按钮。"""
        bid = event.button.id or ""
        if bid == "btn-add-file":
            container = self.query_one("#reconstruct-files-container", Vertical)
            self._file_row_counter += 1
            container.mount(_ReconstructionFileRow(self._file_row_counter))
            return
        if event.button.has_class("btn-remove-reconstruct-file"):
            parent = event.button.parent
            while parent is not None and not isinstance(parent, _ReconstructionFileRow):
                parent = parent.parent
            if isinstance(parent, _ReconstructionFileRow):
                parent.remove()
            return
        if bid == "btn-skill-defer":
            self.action_defer()
            return
        if bid == "btn-skill-reject":
            self.dismiss({"action": "reject", "draft_id": self.draft_id})
            return
        if bid == "btn-skill-resume":
            self.dismiss({"action": "resume", "draft_id": self.draft_id})
            return
        if bid == "btn-skill-cancel-val":
            self.dismiss({"action": "cancel_validation", "draft_id": self.draft_id})
            return
        if bid == "btn-skill-confirm":
            rec, rec_err = self._collect_reconstruction()
            if rec_err:
                self._show_error(rec_err)
                return
            acc, acc_err = self._collect_acceptance()
            if acc_err or acc is None:
                self._show_error(acc_err or "请填写有效的验收条件。")
                return
            self.dismiss({
                "action": "approve",
                "draft_id": self.draft_id,
                **acc,
                "reconstruction": rec,
                "expected_snapshot": self.draft_detail.get("review_snapshot"),
            })
