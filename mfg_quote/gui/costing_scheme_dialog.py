"""Themed side-by-side comparison and management dialog for project costing schemes."""

from __future__ import annotations

import uuid
from typing import Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mfg_quote.engine import analyze_project
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import (
    AuditFinding,
    CostingScheme,
    PartItem,
    PartReviewOverride,
    ProjectAnalysisResult,
    PurchasedItem,
    ShopRatesConfig,
)


def make_scheme_id() -> str:
    """Generate a compact unique costing scheme identifier."""
    return f"sch_{uuid.uuid4().hex[:8]}"


class CostingSchemeCompareDialog(QDialog):
    """Evaluate, compare, create, duplicate, rename, delete, and activate costing schemes."""

    schemes_changed = Signal(list, str)  # schemes: List[CostingScheme], active_scheme_id: str

    def __init__(
        self,
        *,
        parts: List[PartItem],
        purchased_items: List[PurchasedItem],
        rates: ShopRatesConfig,
        audit_findings: Optional[List[AuditFinding]] = None,
        review_overrides: Optional[Dict[str, PartReviewOverride]] = None,
        project_name: str = "",
        schemes: Optional[List[CostingScheme]] = None,
        active_scheme_id: str = "default",
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("核算方案对比与管理")
        self.resize(1020, 440)
        self.setMinimumSize(780, 340)

        self._parts = [p.model_copy(deep=True) for p in parts]
        self._purchased_items = [i.model_copy(deep=True) for i in purchased_items]
        self._rates = rates.model_copy(deep=True)
        self._audit_findings = list(audit_findings or [])
        self._review_overrides = {
            k: v.model_copy(deep=True) for k, v in (review_overrides or {}).items()
        }
        self._project_name = project_name
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")

        loaded = [s.model_copy(deep=True) for s in (schemes or [])]
        if not loaded:
            loaded = [CostingScheme(scheme_id="default", name="默认全套方案")]
        self.schemes: List[CostingScheme] = loaded
        valid_ids = {s.scheme_id for s in self.schemes}
        self.active_scheme_id: str = (
            active_scheme_id if active_scheme_id in valid_ids else self.schemes[0].scheme_id
        )
        self._results_by_id: Dict[str, ProjectAnalysisResult] = {}

        self._build_ui()
        self.apply_theme(self._palette)
        self.refresh_table()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        self.lbl_header = QLabel("对比同一项目的不同零件计入范围（未计入零件仍保留独立工艺与参考成本）")
        self.lbl_header.setObjectName("sectionHint")
        self.lbl_header.setWordWrap(True)
        root.addWidget(self.lbl_header)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "方案名称",
            "计入/总计",
            "不计入",
            "总工时(h)",
            "材料成本",
            "加工成本",
            "自制总成本",
            "最终报价",
            "与当前差额",
        ])
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._sync_button_states)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._on_set_active())

        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 9):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)

        self.btn_set_active = QPushButton("设为当前方案")
        self.btn_set_active.setObjectName("primaryBtn")
        self.btn_set_active.clicked.connect(self._on_set_active)
        btn_row.addWidget(self.btn_set_active)

        self.btn_new = QPushButton("新建方案")
        self.btn_new.clicked.connect(self._on_new_scheme)
        btn_row.addWidget(self.btn_new)

        self.btn_duplicate = QPushButton("复制方案")
        self.btn_duplicate.clicked.connect(self._on_duplicate_scheme)
        btn_row.addWidget(self.btn_duplicate)

        self.btn_rename = QPushButton("重命名")
        self.btn_rename.clicked.connect(self._on_rename_scheme)
        btn_row.addWidget(self.btn_rename)

        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("mutedDangerBtn")
        self.btn_delete.clicked.connect(self._on_delete_scheme)
        btn_row.addWidget(self.btn_delete)

        btn_row.addStretch(1)

        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_close)

        for b in (
            self.btn_set_active,
            self.btn_new,
            self.btn_duplicate,
            self.btn_rename,
            self.btn_delete,
            self.btn_close,
        ):
            b.setProperty("compact", "true")
            b.setFixedHeight(30)

        root.addLayout(btn_row)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.table.setStyleSheet(
            f"QTableWidget {{ gridline-color: transparent; border: 1px solid {palette.border}; }}"
            f"QTableWidget::item {{ border-bottom: 1px solid {palette.divider}; padding: 4px 8px; }}"
        )
        if self._results_by_id:
            self._render_rows()

    def _evaluate_all(self) -> None:
        self._results_by_id.clear()
        for sch in self.schemes:
            self._results_by_id[sch.scheme_id] = analyze_project(
                self._parts,
                self._purchased_items,
                self._rates,
                audit_findings=self._audit_findings,
                project_name=self._project_name,
                review_overrides=self._review_overrides,
                excluded_drawing_nos=sch.excluded_drawing_nos,
                scheme_id=sch.scheme_id,
                scheme_name=sch.name,
            )

    def refresh_table(self) -> None:
        self._evaluate_all()
        self._render_rows()

    def _render_rows(self) -> None:
        pal = self._palette
        prev_selected_id = self._selected_scheme_id()
        active_res = self._results_by_id.get(self.active_scheme_id)
        active_quote = active_res.grand_total_quote if active_res is not None else 0.0

        self.table.setRowCount(len(self.schemes))
        target_row = 0
        for row, sch in enumerate(self.schemes):
            res = self._results_by_id[sch.scheme_id]
            is_active = sch.scheme_id == self.active_scheme_id
            if prev_selected_id and sch.scheme_id == prev_selected_id:
                target_row = row
            elif prev_selected_id is None and is_active:
                target_row = row

            mach_weld = res.total_machining_cost + res.total_welding_cost
            diff = round(res.grand_total_quote - active_quote, 2)
            name_txt = f"[当前] {sch.name}" if is_active else sch.name
            diff_txt = "¥0.00" if is_active else f"{diff:+,.2f}"

            vals = [
                name_txt,
                f"{res.included_part_types}/{res.total_part_types}",
                str(res.excluded_part_types),
                f"{res.total_hours:,.1f}",
                f"¥{res.total_material_cost:,.2f}",
                f"¥{mach_weld:,.2f}",
                f"¥{res.self_made_cost:,.2f}",
                f"¥{res.grand_total_quote:,.2f}",
                diff_txt,
            ]
            for col, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, sch.scheme_id)
                    if sch.notes:
                        item.setToolTip(sch.notes)
                elif col in (1, 2):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                else:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

                if is_active:
                    f = QFont(item.font())
                    f.setBold(True)
                    item.setFont(f)
                    item.setBackground(QColor(pal.badge_run_bg))
                    item.setForeground(QColor(pal.badge_run_fg))
                elif col == 8:
                    if diff < -0.005:
                        item.setForeground(QColor(pal.kpi_success_fg))
                    elif diff > 0.005:
                        item.setForeground(QColor(pal.kpi_danger_fg))
                elif col == 2 and res.excluded_part_types > 0:
                    item.setForeground(QColor(pal.kpi_warn_fg))

                self.table.setItem(row, col, item)

        if self.schemes:
            self.table.selectRow(target_row)
        self._sync_button_states()

    def _selected_scheme_id(self) -> Optional[str]:
        row = self.table.currentRow()
        if not (0 <= row < self.table.rowCount()):
            return None
        it = self.table.item(row, 0)
        if it is None:
            return None
        sid = str(it.data(Qt.ItemDataRole.UserRole) or "").strip()
        return sid or None

    def _find_scheme(self, scheme_id: Optional[str]) -> Optional[CostingScheme]:
        if not scheme_id:
            return None
        return next((s for s in self.schemes if s.scheme_id == scheme_id), None)

    def _sync_button_states(self) -> None:
        sel = self._find_scheme(self._selected_scheme_id())
        has_sel = sel is not None
        self.btn_set_active.setEnabled(has_sel and sel.scheme_id != self.active_scheme_id)
        self.btn_duplicate.setEnabled(has_sel)
        self.btn_rename.setEnabled(has_sel)
        self.btn_delete.setEnabled(has_sel and len(self.schemes) > 1)

    def _emit_changed(self) -> None:
        self.schemes_changed.emit(
            [s.model_copy(deep=True) for s in self.schemes],
            self.active_scheme_id,
        )

    def _on_set_active(self) -> None:
        sid = self._selected_scheme_id()
        if not sid or sid == self.active_scheme_id:
            return
        if self._find_scheme(sid) is None:
            return
        self.active_scheme_id = sid
        self._render_rows()
        self._emit_changed()

    def _on_new_scheme(self) -> None:
        name, ok = QInputDialog.getText(
            self, "新建核算方案", "请输入新方案名称（默认包含全部零件）：", text="新核算方案"
        )
        if not ok or not name.strip():
            return
        new_sch = CostingScheme(scheme_id=make_scheme_id(), name=name.strip())
        self.schemes.append(new_sch)
        self.active_scheme_id = new_sch.scheme_id
        self.refresh_table()
        self._emit_changed()

    def _on_duplicate_scheme(self) -> None:
        src = self._find_scheme(self._selected_scheme_id())
        if src is None:
            return
        name, ok = QInputDialog.getText(
            self, "复制核算方案", "请输入副本方案名称：", text=f"{src.name} 副本"
        )
        if not ok or not name.strip():
            return
        dup = CostingScheme(
            scheme_id=make_scheme_id(),
            name=name.strip(),
            excluded_drawing_nos=list(src.excluded_drawing_nos),
            notes=src.notes,
        )
        self.schemes.append(dup)
        self.active_scheme_id = dup.scheme_id
        self.refresh_table()
        self._emit_changed()

    def _on_rename_scheme(self) -> None:
        src = self._find_scheme(self._selected_scheme_id())
        if src is None:
            return
        name, ok = QInputDialog.getText(
            self, "重命名核算方案", "请输入新的方案名称：", text=src.name
        )
        if not ok or not name.strip():
            return
        src.name = name.strip()
        self.refresh_table()
        self._emit_changed()

    def _on_delete_scheme(self) -> None:
        if len(self.schemes) <= 1:
            return
        src = self._find_scheme(self._selected_scheme_id())
        if src is None:
            return
        ans = QMessageBox.question(
            self,
            "删除核算方案",
            f"确认删除核算方案「{src.name}」吗？（不会删除任何零件数据）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self.schemes = [s for s in self.schemes if s.scheme_id != src.scheme_id]
        if self.active_scheme_id == src.scheme_id:
            self.active_scheme_id = self.schemes[0].scheme_id
        self.refresh_table()
        self._emit_changed()
