"""Rich theme-aware visual QA & 3D/2D quality score inspection dialog."""

from __future__ import annotations

import html
import math
import os
from typing import Dict, List, Optional, Tuple

import shiboken6
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..quality_score import QualityScoreResult, compute_task_quality_score, parse_task_qa_issues
from ..schemas import QAIssue, TaskRecord, is_task_non_part
from .icons import make_icon
from .image_viewer import ImageViewerWidget
from .styles import ThemePalette, get_theme_palette

_SEVERITY_LABELS: Dict[str, str] = {
    "critical": "严重",
    "warning": "警告",
    "info": "提示",
}

_CATEGORY_LABELS: Dict[str, str] = {
    "geometry_3d": "3D 几何",
    "drawing_2d": "2D 工程图",
    "title_block": "标题栏",
    "": "综合",
}


def _tier_colors(tier: str, pal: ThemePalette) -> Tuple[str, str, str]:
    """Return (bg, fg, border) hex colors for a semantic quality tier."""
    if tier == "ok":
        return pal.badge_ok_bg, pal.badge_ok_fg, pal.success_border
    if tier == "info":
        return pal.badge_run_bg, pal.badge_run_fg, pal.primary_border
    if tier == "warn":
        return pal.badge_warn_bg, pal.badge_warn_fg, pal.border_strong
    if tier == "err":
        return pal.badge_err_bg, pal.badge_err_fg, pal.danger_border
    return pal.surface_alt_bg, pal.text, pal.border


def _score_tier_for_int(val: Optional[int]) -> str:
    if val is None:
        return "none"
    if val >= 85:
        return "ok"
    if val >= 70:
        return "info"
    if val >= 50:
        return "warn"
    return "err"


def _dim_coverage_tier(gen_cnt: Optional[int], orig_cnt: Optional[int]) -> str:
    if gen_cnt is None or orig_cnt is None or orig_cnt <= 0:
        return "none"
    ratio = float(gen_cnt) / float(orig_cnt)
    if ratio >= 0.85:
        return "ok"
    if ratio >= 0.65:
        return "info"
    if ratio >= 0.45:
        return "warn"
    return "err"


def _mass_diff_tier(mass_diff_pct: Optional[float]) -> str:
    if mass_diff_pct is None or not math.isfinite(mass_diff_pct):
        return "none"
    ad = abs(float(mass_diff_pct))
    if ad <= 5.0:
        return "ok"
    if ad <= 15.0:
        return "info"
    if ad <= 25.0:
        return "warn"
    return "err"


class QADetailDialog(QDialog):
    """Detailed visual QA report, 3D/2D split KPI cards, side-by-side preview, and action triggers."""

    def __init__(
        self,
        task: TaskRecord,
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self.task: TaskRecord = task
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self.selected_action: str = ""
        self.score_result: QualityScoreResult = compute_task_quality_score(task)
        self.issues: List[QAIssue] = parse_task_qa_issues(task)
        self.kpi_cards: Dict[str, QFrame] = {}
        self._rows_resized_once: bool = False
        self._resizing_rows: bool = False
        self._last_tbl_width: int = -1

        title_id = task.drawing_number or task.part_name or task.task_id
        self.setWindowTitle(f"视觉质检与质量评分详情 - {title_id}")
        self.setMinimumSize(820, 580)
        target_w, target_h = 1060, 740
        scr = self.screen() or QApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            if avail.width() > 0 and avail.height() > 0:
                if avail.width() < target_w + 24:
                    target_w = max(self.minimumWidth(), min(target_w, avail.width() - 24))
                if avail.height() < target_h + 48:
                    target_h = max(self.minimumHeight(), min(target_h, avail.height() - 48))
        self.resize(target_w, target_h)

        self._build_ui()

    def _make_kpi_card(
        self,
        key: str,
        title: str,
        value_text: str,
        subtitle: str,
        tier: str,
        tooltip: str = "",
    ) -> QFrame:
        pal = self._palette
        bg, fg, border = _tier_colors(tier, pal)
        sub_fg = pal.text_muted if tier == "none" else fg

        card = QFrame(self)
        card.setObjectName(f"qaKpiCard_{key}")
        card.setStyleSheet(
            f"QFrame#qaKpiCard_{key} {{"
            f"  background-color: {bg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 6px;"
            f"}}"
        )
        if tooltip:
            card.setToolTip(tooltip)

        v = QVBoxLayout(card)
        v.setContentsMargins(10, 7, 10, 7)
        v.setSpacing(2)

        lbl_title = QLabel(title, card)
        lbl_title.setStyleSheet(
            f"color: {sub_fg}; font-size: 11px; font-weight: 600; background: transparent;"
        )
        lbl_val = QLabel(value_text, card)
        lbl_val.setStyleSheet(
            f"color: {fg}; font-size: 16px; font-weight: 700; background: transparent;"
        )
        lbl_sub = QLabel(subtitle, card)
        lbl_sub.setStyleSheet(
            f"color: {sub_fg}; font-size: 11px; background: transparent;"
        )

        v.addWidget(lbl_title)
        v.addWidget(lbl_val)
        v.addWidget(lbl_sub)
        self.kpi_cards[key] = card
        return card

    def _make_viewer_panel(self, title: str, empty_hint: str) -> Tuple[QFrame, ImageViewerWidget]:
        pal = self._palette
        frame = QFrame(self)
        frame.setStyleSheet(
            f"QFrame {{ background-color: {pal.surface_bg}; border: 1px solid {pal.border}; border-radius: 6px; }}"
        )
        v = QVBoxLayout(frame)
        v.setContentsMargins(4, 4, 4, 4)
        v.setSpacing(2)

        hdr = QLabel(title, frame)
        hdr.setStyleSheet(
            f"color: {pal.group_title}; font-size: 12px; font-weight: 700; "
            f"padding: 2px 6px; border: none; background: transparent;"
        )
        v.addWidget(hdr)

        viewer = ImageViewerWidget(
            allow_rotate=False,
            empty_hint=empty_hint,
            palette=pal,
            parent=frame,
        )
        v.addWidget(viewer, stretch=1)
        return frame, viewer

    def _build_ui(self) -> None:
        pal = self._palette
        t = self.task
        qr = self.score_result
        spec = t.get_spec()
        is_np = is_task_non_part(t)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # ---- 1. Header identity banner ----
        cat_txt = spec.category if spec is not None else ("非零件图" if is_np else "未识别")
        rw_cnt = int(t.qa_repair_round or 0)
        header_frame = QFrame(self)
        header_frame.setObjectName("qaIdentityBanner")
        header_frame.setStyleSheet(
            f"QFrame#qaIdentityBanner {{"
            f"  background-color: {pal.surface_alt_bg};"
            f"  border: 1px solid {pal.border};"
            f"  border-radius: 6px;"
            f"}}"
        )
        h_v = QVBoxLayout(header_frame)
        h_v.setContentsMargins(10, 8, 10, 8)
        h_v.setSpacing(6)

        self.lbl_identity = QLabel(
            f"<b>图号：</b>{html.escape(t.drawing_number or '-')} &nbsp;|&nbsp; "
            f"<b>名称：</b>{html.escape(t.part_name or '-')} &nbsp;|&nbsp; "
            f"<b>材料：</b>{html.escape(t.material or '-')} &nbsp;|&nbsp; "
            f"<b>类别：</b>{html.escape(cat_txt)} &nbsp;|&nbsp; "
            f"<b>返工轮次：</b>第 {rw_cnt} 轮 &nbsp;|&nbsp; "
            f"<b>质检状态：</b>{html.escape(t.qa_status or '未质检')}",
            header_frame,
        )
        self.lbl_identity.setWordWrap(True)
        self.lbl_identity.setStyleSheet(f"color: {pal.text}; font-size: 12px; background: transparent;")
        h_v.addWidget(self.lbl_identity)

        # 5 compact KPI cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)

        if qr.source == "qa_visual" and qr.score is not None:
            ov_val = f"{qr.score} / 100 ({qr.grade})"
            ov_sub = "AI 视觉质检"
        elif qr.source == "physics_auto" and qr.score is not None:
            ov_val = f"初评 {qr.score} ({qr.grade})"
            ov_sub = "客观物理/产物初评"
        elif qr.score == 0:
            ov_val = "0 / 100 (F)"
            ov_sub = "SolidWorks 建模失败"
        else:
            ov_val = "-"
            ov_sub = "待建模或质检"

        s3_val = f"{qr.score_3d} / 100" if qr.score_3d is not None else "-"
        s2_val = f"{qr.score_2d} / 100" if qr.score_2d is not None else "-"

        if qr.gen_dim_count is not None or qr.orig_dim_count is not None:
            g_str = str(qr.gen_dim_count) if qr.gen_dim_count is not None else "-"
            o_str = str(qr.orig_dim_count) if qr.orig_dim_count is not None else "-"
            if qr.gen_dim_count is not None and qr.orig_dim_count is not None and qr.orig_dim_count > 0:
                pct = min(999, round(qr.gen_dim_count / qr.orig_dim_count * 100))
                dim_val = f"{g_str} / {o_str} ({pct}%)"
            else:
                dim_val = f"{g_str} / {o_str}"
        else:
            dim_val = "-"

        if t.mass_diff_pct is not None and math.isfinite(t.mass_diff_pct):
            wt_val = f"{t.mass_diff_pct:+.1f}%"
            bp_s = f"{t.bom_weight_kg:g}kg" if t.bom_weight_kg is not None else "-"
            c_s = f"{t.calculated_mass_kg:.3f}kg" if t.calculated_mass_kg is not None else "-"
            wt_sub = f"蓝图 {bp_s} / 3D {c_s}"
        else:
            wt_val = "-"
            wt_sub = "无重量核对数据"

        kpi_row.addWidget(
            self._make_kpi_card("overall", "综合质量分", ov_val, ov_sub, qr.tier, tooltip=qr.tooltip),
            stretch=1,
        )
        kpi_row.addWidget(
            self._make_kpi_card(
                "score_3d",
                "3D 几何分",
                s3_val,
                "实体造型还原度",
                _score_tier_for_int(qr.score_3d),
            ),
            stretch=1,
        )
        kpi_row.addWidget(
            self._make_kpi_card(
                "score_2d",
                "2D 工程图分",
                s2_val,
                "视图与标注完整度",
                _score_tier_for_int(qr.score_2d),
            ),
            stretch=1,
        )
        kpi_row.addWidget(
            self._make_kpi_card(
                "dims",
                "标注覆盖个数",
                dim_val,
                "SW 生成 / 原蓝图",
                _dim_coverage_tier(qr.gen_dim_count, qr.orig_dim_count),
            ),
            stretch=1,
        )
        kpi_row.addWidget(
            self._make_kpi_card(
                "weight",
                "重量核对",
                wt_val,
                wt_sub,
                _mass_diff_tier(t.mass_diff_pct),
            ),
            stretch=1,
        )
        h_v.addLayout(kpi_row)
        root.addWidget(header_frame)

        # ---- 2. Visual Comparison Splitter (3 side-by-side async ImageViewerWidgets) ----
        self.preview_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        p_orig, self.viewer_orig = self._make_viewer_panel("原始蓝图", "无原始蓝图图像")
        p_3d, self.viewer_3d = self._make_viewer_panel("SW 3D 模型预览", "尚未生成 3D 预览")
        p_drw, self.viewer_drw = self._make_viewer_panel("SW 2D 工程图预览", "尚未生成工程图预览")
        self.preview_splitter.addWidget(p_orig)
        self.preview_splitter.addWidget(p_3d)
        self.preview_splitter.addWidget(p_drw)
        self.preview_splitter.setStretchFactor(0, 1)
        self.preview_splitter.setStretchFactor(1, 1)
        self.preview_splitter.setStretchFactor(2, 1)
        root.addWidget(self.preview_splitter, stretch=3)

        self.viewer_orig.set_image_async(t.image_path, t.rotation_deg)
        self.viewer_3d.set_image_async(t.preview_3d_path, 0)
        self.viewer_drw.set_image_async(t.preview_drw_path, 0)

        # ---- 3. Bottom QTabWidget ----
        self.detail_tabs = QTabWidget(self)

        # Tab 1: Structured issues table + concise summary
        tab_issues = QWidget(self.detail_tabs)
        v_iss = QVBoxLayout(tab_issues)
        v_iss.setContentsMargins(8, 8, 8, 8)
        v_iss.setSpacing(6)

        summary_line = self._extract_concise_summary(t, qr)
        self.lbl_issue_summary = QLabel(summary_line, tab_issues)
        self.lbl_issue_summary.setObjectName("tipBanner")
        self.lbl_issue_summary.setWordWrap(True)
        v_iss.addWidget(self.lbl_issue_summary)

        self.tbl_issues = QTableWidget(len(self.issues), 4, tab_issues)
        self.tbl_issues.setHorizontalHeaderLabels(["严重度", "分类", "问题描述", "可执行修改建议"])
        self.tbl_issues.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_issues.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_issues.setAlternatingRowColors(True)
        self.tbl_issues.setWordWrap(True)
        self.tbl_issues.verticalHeader().setVisible(False)
        hdr = self.tbl_issues.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tbl_issues.setColumnWidth(0, 68)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tbl_issues.setColumnWidth(1, 92)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)

        for r_idx, iss in enumerate(self.issues):
            sev_txt = _SEVERITY_LABELS.get(iss.severity, iss.severity)
            it_sev = QTableWidgetItem(sev_txt)
            it_sev.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if iss.severity == "critical":
                it_sev.setBackground(QBrush(QColor(pal.badge_err_bg)))
                it_sev.setForeground(QBrush(QColor(pal.badge_err_fg)))
            elif iss.severity == "warning":
                it_sev.setBackground(QBrush(QColor(pal.badge_warn_bg)))
                it_sev.setForeground(QBrush(QColor(pal.badge_warn_fg)))
            else:
                it_sev.setBackground(QBrush(QColor(pal.badge_run_bg)))
                it_sev.setForeground(QBrush(QColor(pal.badge_run_fg)))

            cat_label = _CATEGORY_LABELS.get(iss.category, "综合")
            it_cat = QTableWidgetItem(cat_label)
            it_cat.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            it_desc = QTableWidgetItem(iss.description or "-")
            it_fix = QTableWidgetItem(iss.suggested_fix or "-")

            self.tbl_issues.setItem(r_idx, 0, it_sev)
            self.tbl_issues.setItem(r_idx, 1, it_cat)
            self.tbl_issues.setItem(r_idx, 2, it_desc)
            self.tbl_issues.setItem(r_idx, 3, it_fix)

        v_iss.addWidget(self.tbl_issues, stretch=1)
        self.detail_tabs.addTab(tab_issues, f"缺陷与修改建议 ({len(self.issues)})")

        # Tab 2: Raw QA report + quality score breakdown
        tab_raw = QWidget(self.detail_tabs)
        v_raw = QVBoxLayout(tab_raw)
        v_raw.setContentsMargins(8, 8, 8, 8)
        self.txt_raw_report = QPlainTextEdit(tab_raw)
        self.txt_raw_report.setReadOnly(True)
        raw_parts: List[str] = ["[质量评分拆解]", qr.tooltip]
        qa_sum = (t.qa_summary or "").strip()
        if qa_sum:
            raw_parts.extend(["", "[视觉质检完整报告]", qa_sum])
        else:
            raw_parts.extend(["", "[视觉质检完整报告]", "尚未执行视觉质检，暂无报告原文。"])
        self.txt_raw_report.setPlainText("\n".join(raw_parts))
        v_raw.addWidget(self.txt_raw_report, stretch=1)
        self.detail_tabs.addTab(tab_raw, "完整质检报告原文")

        root.addWidget(self.detail_tabs, stretch=2)
        self.detail_tabs.currentChanged.connect(self._on_detail_tab_changed)

        # ---- 4. Footer button bar ----
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        has_spec = spec is not None
        has_pdf = bool(t.pdf_path) and os.path.isfile(t.pdf_path)
        can_run_qa = (
            (not is_np)
            and bool(t.image_path)
            and os.path.exists(t.image_path)
            and bool(t.preview_drw_path)
            and os.path.exists(t.preview_drw_path)
        )

        self.btn_run_qa = QPushButton("重新执行视觉质检", self)
        self.btn_run_qa.setIconSize(QSize(14, 14))
        self.btn_run_qa.setIcon(make_icon("shield-check", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_run_qa.setEnabled(can_run_qa)
        self.btn_run_qa.clicked.connect(lambda: self._choose_action("run_qa"))

        self.btn_rework_3d = QPushButton("重建 3D 返工", self)
        self.btn_rework_3d.setObjectName("primaryBtn")
        self.btn_rework_3d.setIconSize(QSize(14, 14))
        self.btn_rework_3d.setIcon(make_icon("cube", "#ffffff", disabled_color=pal.text_disabled, size=14))
        self.btn_rework_3d.setEnabled((not is_np) and has_spec)
        self.btn_rework_3d.clicked.connect(lambda: self._choose_action("rework_3d"))

        self.btn_reannotate_2d = QPushButton("仅重标 2D 工程图", self)
        self.btn_reannotate_2d.setIconSize(QSize(14, 14))
        self.btn_reannotate_2d.setIcon(make_icon("drawing", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_reannotate_2d.setEnabled((not is_np) and has_spec)
        self.btn_reannotate_2d.clicked.connect(lambda: self._choose_action("reannotate_2d"))

        self.btn_mark_pass = QPushButton("标记为人工合格", self)
        self.btn_mark_pass.setIconSize(QSize(14, 14))
        self.btn_mark_pass.setIcon(make_icon("check", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_mark_pass.setEnabled(not is_np)
        self.btn_mark_pass.clicked.connect(lambda: self._choose_action("mark_pass"))

        self.btn_open_pdf = QPushButton("打开工程图 PDF", self)
        self.btn_open_pdf.setIconSize(QSize(14, 14))
        self.btn_open_pdf.setIcon(make_icon("external-link", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_open_pdf.setEnabled(has_pdf)
        self.btn_open_pdf.clicked.connect(lambda: self._choose_action("open_pdf"))

        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.reject)

        btn_row.addWidget(self.btn_run_qa)
        btn_row.addWidget(self.btn_rework_3d)
        btn_row.addWidget(self.btn_reannotate_2d)
        btn_row.addWidget(self.btn_mark_pass)
        btn_row.addWidget(self.btn_open_pdf)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        root.addLayout(btn_row)

    @staticmethod
    def _extract_concise_summary(task: TaskRecord, qr: QualityScoreResult) -> str:
        for raw_line in (task.qa_summary or "").splitlines():
            line = raw_line.strip()
            if line.startswith("摘要：") or line.startswith("摘要:"):
                return line
        first_line = next(
            (ln.strip() for ln in (task.qa_summary or "").splitlines() if ln.strip()),
            "",
        )
        if first_line:
            return first_line
        if qr.source == "physics_auto":
            return f"当前尚未运行 AI 视觉质检，以上为客观物理/产物初评（{qr.score} 分，等级 {qr.grade}）。"
        if qr.score == 0:
            return "SolidWorks 建模失败，请检查规格参数或脚本错误。"
        return "暂无视觉质检缺陷记录。"

    def _choose_action(self, action: str) -> None:
        self.selected_action = action
        self.accept()

    def _on_detail_tab_changed(self, index: int) -> None:
        if index == 0:
            self._resize_issue_rows_if_needed()

    def _resize_issue_rows_if_needed(self, *, force: bool = False) -> None:
        if self._resizing_rows or not hasattr(self, "tbl_issues"):
            return
        if self.tbl_issues.rowCount() == 0:
            return
        vp = self.tbl_issues.viewport()
        cur_w = vp.width() if vp is not None else 0
        if cur_w <= 0:
            return
        if not force and self._rows_resized_once and abs(cur_w - self._last_tbl_width) < 4:
            return
        self._resizing_rows = True
        try:
            self.tbl_issues.resizeRowsToContents()
            self._rows_resized_once = True
            self._last_tbl_width = cur_w
        finally:
            self._resizing_rows = False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._on_deferred_show_resize)

    def _on_deferred_show_resize(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._resize_issue_rows_if_needed(force=True)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._resize_issue_rows_if_needed()

    def _clear_viewers(self) -> None:
        for viewer in (self.viewer_orig, self.viewer_3d, self.viewer_drw):
            viewer.clear()

    def done(self, r: int) -> None:
        self._clear_viewers()
        super().done(r)

    def closeEvent(self, event) -> None:
        self._clear_viewers()
        super().closeEvent(event)
