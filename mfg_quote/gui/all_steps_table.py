"""Tab 2: Flattened cross-part process step review & inline batch parameter editing table."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mfg_quote import ALL_STEP_WORKCENTERS, REVIEW_STATUS_OPTIONS
from mfg_quote.gui.equipment_media import load_equipment_icon
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.part_review_panel import (
    EquipmentComboDelegate,
    WorkcenterComboDelegate,
    format_equipment_cell_text,
    resolve_equipment_selection,
)
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import ProcessStep, ProjectAnalysisResult, ShopRatesConfig


@dataclass(frozen=True)
class _StepRowRef:
    drawing_no: str
    part_name: str
    review_status: str
    batch_qty: int
    step_index: int
    step: ProcessStep
    included_in_cost: bool = True


class AllStepsTableWidget(QWidget):
    """Unified flat table showing EVERY process step of EVERY part for fast cross-part review & inline edits."""

    step_edited = Signal(str, int, object)  # drawing_no, step_index, updated ProcessStep
    jump_to_part_requested = Signal(str)  # drawing_no

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._result: Optional[ProjectAnalysisResult] = None
        self._row_refs: List[_StepRowRef] = []
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._loading = False

        self._build_ui()

    def _current_rates(self) -> ShopRatesConfig:
        if self._result is not None:
            return self._result.rates
        return ShopRatesConfig.workshop_standard_rates()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        # Filter bar
        f_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索图号、零件名、工序名称、设备编码或工序内容...")
        self.search_edit.textChanged.connect(self._refresh_table)
        f_row.addWidget(self.search_edit, 2)

        self.wc_filter = QComboBox()
        self.wc_filter.addItem("全部工种")
        self.wc_filter.addItems(list(ALL_STEP_WORKCENTERS))
        self.wc_filter.currentIndexChanged.connect(self._refresh_table)
        f_row.addWidget(self.wc_filter)

        self.equip_filter = QComboBox()
        self.equip_filter.addItem("全部设备", "")
        self.equip_filter.currentIndexChanged.connect(self._refresh_table)
        f_row.addWidget(self.equip_filter)

        self.status_filter = QComboBox()
        self.status_filter.addItem("全部复审状态")
        self.status_filter.addItems(list(REVIEW_STATUS_OPTIONS))
        self.status_filter.currentIndexChanged.connect(self._refresh_table)
        f_row.addWidget(self.status_filter)

        self.sort_cost_chk = QCheckBox("按费用降序")
        self.sort_cost_chk.toggled.connect(self._refresh_table)
        f_row.addWidget(self.sort_cost_chk)

        self.subtotal_label = QLabel("当前筛选：0 道工序 | 合计 0.0 h | 费用 ¥0.00")
        self.subtotal_label.setObjectName("accentLabel")
        f_row.addWidget(self.subtotal_label)
        lay.addLayout(f_row)

        # 14-column flattened editable step table
        self.table = QTableWidget(0, 14)
        self.table.setHorizontalHeaderLabels([
            "复审状态",
            "图号",
            "零件名称",
            "批次件数",
            "工序号",
            "工序名称",
            "工种",
            "调用设备",
            "工序内容",
            "准备(分)",
            "单件(分)",
            "合计(h)",
            "费率(元/h)",
            "工序费用(元)",
        ])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.setItemDelegateForColumn(6, WorkcenterComboDelegate(self.table))
        self.table.setItemDelegateForColumn(
            7, EquipmentComboDelegate(self._current_rates, self.table)
        )
        self.table.itemChanged.connect(self._on_cell_changed)

        hdr = self.table.horizontalHeader()
        hdr.setMinimumSectionSize(55)
        hdr.setStretchLastSection(False)
        for c in range(14):
            if c not in (5, 7, 8):
                hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        for c, init_w in ((5, 180), (7, 185), (8, 260)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(c, init_w)
        lay.addWidget(self.table, 1)

    def apply_theme(self, palette: ThemePalette) -> None:
        """Apply active ThemePalette to status cells and subcontract row tints."""
        self._palette = palette
        if self._result is not None:
            self._refresh_table()

    def build_row_context_menu(self, row: int) -> Optional[QMenu]:
        """Build a context menu for the given table row (returns None if row is out of range)."""
        if not (0 <= row < len(self._row_refs)):
            return None
        ref = self._row_refs[row]
        p = self._palette
        menu = QMenu(self)
        act_jump = menu.addAction(
            make_icon("external-link", p.text_secondary, disabled_color=p.text_disabled, size=14),
            "跳转到该零件复审工作台",
        )
        act_jump.triggered.connect(lambda _checked=False, dno=ref.drawing_no: self.jump_to_part_requested.emit(dno))

        act_copy = menu.addAction(
            make_icon("copy", p.text_secondary, disabled_color=p.text_disabled, size=14),
            "复制图号与工序名称",
        )
        act_copy.triggered.connect(
            lambda _checked=False, text=f"{ref.drawing_no} {ref.part_name} - {ref.step.name}": (
                QApplication.clipboard().setText(text) if QApplication.clipboard() else None
            )
        )
        return menu

    def _show_context_menu(self, pos: QPoint) -> None:
        item = self.table.itemAt(pos)
        row = item.row() if item is not None else self.table.currentRow()
        menu = self.build_row_context_menu(row)
        if menu is not None:
            menu.exec(self.table.viewport().mapToGlobal(pos))

    def _sync_equipment_filter(self, rates: ShopRatesConfig) -> None:
        prev_code = str(self.equip_filter.currentData() or "")
        self.equip_filter.blockSignals(True)
        try:
            self.equip_filter.clear()
            self.equip_filter.setIconSize(QSize(36, 27))
            self.equip_filter.addItem("全部设备", "")
            for eq in rates.equipment_catalog:
                icon = load_equipment_icon(eq, 36, 27)
                label = f"{eq.code} | {eq.name}"
                if not icon.isNull():
                    self.equip_filter.addItem(icon, label, eq.code)
                else:
                    self.equip_filter.addItem(label, eq.code)
            pos = self.equip_filter.findData(prev_code)
            self.equip_filter.setCurrentIndex(pos if pos >= 0 else 0)
        finally:
            self.equip_filter.blockSignals(False)

    def set_result(self, result: ProjectAnalysisResult) -> None:
        self._result = result
        self._sync_equipment_filter(result.rates)
        self._refresh_table()

    def _apply_status_cell_style(self, item: QTableWidgetItem, status: str) -> None:
        p = self._palette
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if status == "已复审":
            item.setBackground(QColor(p.badge_ok_bg))
            item.setForeground(QColor(p.badge_ok_fg))
        elif status == "已调整":
            item.setBackground(QColor(p.badge_run_bg))
            item.setForeground(QColor(p.badge_run_fg))
        elif status == "存疑待核":
            item.setBackground(QColor(p.badge_warn_bg))
            item.setForeground(QColor(p.badge_warn_fg))
        else:
            item.setForeground(QColor(p.text_muted))

    def _refresh_table(self) -> None:
        if self._result is None:
            return
        kw = self.search_edit.text().strip().lower()
        wc_mode = self.wc_filter.currentText()
        eq_filter_code = str(self.equip_filter.currentData() or "")
        st_mode = self.status_filter.currentText()
        sort_by_cost = self.sort_cost_chk.isChecked()
        batch_sets = self._result.rates.batch_sets
        rates: ShopRatesConfig = self._result.rates
        p = self._palette

        refs: List[_StepRowRef] = []
        for part in self._result.parts:
            if st_mode != "全部复审状态" and part.review_status != st_mode:
                continue
            b_qty = part.qty * batch_sets
            for idx, step in enumerate(part.process_steps):
                if wc_mode != "全部工种" and step.workcenter != wc_mode:
                    continue
                if eq_filter_code and (step.equipment_code or "") != eq_filter_code:
                    continue
                if kw:
                    hay = (
                        f"{part.drawing_no} {part.name} {step.name} {step.workcenter} "
                        f"{step.equipment_code or ''} {step.equipment} {step.description}"
                    ).lower()
                    if kw not in hay:
                        continue
                refs.append(
                    _StepRowRef(
                        drawing_no=part.drawing_no,
                        part_name=part.name,
                        review_status=part.review_status,
                        batch_qty=b_qty,
                        step_index=idx,
                        step=step,
                        included_in_cost=bool(part.included_in_cost),
                    )
                )

        if sort_by_cost:
            refs.sort(key=lambda r: (-r.step.cost_rmb, r.drawing_no, r.step.step_no))

        prev_row = self.table.currentRow()
        muted_fg = QColor(p.text_muted)
        disabled_fg = QColor(p.text_disabled)
        ht_bg = QColor(p.subcontract_ht_bg)
        sf_bg = QColor(p.subcontract_sf_bg)
        self._loading = True
        self.table.setUpdatesEnabled(False)
        try:
            self._row_refs = refs
            self.table.setRowCount(len(refs))
            tot_h = 0.0
            tot_cost = 0.0
            excl_step_cnt = 0

            for r, ref in enumerate(refs):
                st = ref.step
                is_inhouse = st.step_type == "inhouse"
                eff_rate = st.effective_rate(rates)
                if ref.included_in_cost:
                    tot_h += st.total_hours if is_inhouse else 0.0
                    tot_cost += st.cost_rmb
                else:
                    excl_step_cnt += 1
                eq_display = format_equipment_cell_text(st, rates)
                dno_display = ref.drawing_no if ref.included_in_cost else f"[不计入] {ref.drawing_no}"

                vals = [
                    ref.review_status,
                    dno_display,
                    ref.part_name,
                    str(ref.batch_qty),
                    str(st.step_no),
                    st.name,
                    st.workcenter,
                    eq_display,
                    st.description,
                    f"{st.setup_minutes:.1f}" if is_inhouse else "0.0",
                    f"{st.run_minutes_per_unit:.1f}" if is_inhouse else "0.0",
                    f"{st.total_hours:.2f}" if is_inhouse else "0.00",
                    f"{eff_rate:.1f}" if is_inhouse else "-",
                    f"{st.cost_rmb:.2f}",
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(txt)
                    if c == 1:
                        item.setData(Qt.ItemDataRole.UserRole, ref.drawing_no)
                    if c in (3, 4, 9, 10, 11, 12, 13):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    elif c == 0:
                        self._apply_status_cell_style(item, ref.review_status)
                    elif c == 7 and is_inhouse:
                        item.setData(Qt.ItemDataRole.UserRole, st.equipment_code or "")
                        linked_eq = rates.get_equipment(st.equipment_code)
                        if linked_eq is not None:
                            item.setToolTip(
                                f"{linked_eq.code} | {linked_eq.name} (¥{linked_eq.hourly_rate:.1f}/h)\n{linked_eq.notes}"
                            )
                        else:
                            item.setToolTip(f"按工种默认：{st.equipment} (¥{eff_rate:.1f}/h)")

                    editable = False
                    if c in (5, 6, 8):
                        editable = True
                    elif is_inhouse and c in (7, 9, 10, 12):
                        editable = True
                    elif not is_inhouse and c == 13:
                        editable = True

                    if not editable:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        if c not in (0, 1, 2):
                            item.setForeground(muted_fg)

                    if not ref.included_in_cost:
                        item.setForeground(disabled_fg)
                        item.setToolTip("当前方案不计入总成本（仍保留独立工艺与参考成本）")

                    if c != 0 or ref.review_status == "待复审":
                        if st.step_type == "subcontract_ht":
                            item.setBackground(ht_bg)
                        elif st.step_type == "subcontract_sf":
                            item.setBackground(sf_bg)

                    self.table.setItem(r, c, item)

            excl_note = f"（另 {excl_step_cnt} 道不计入）" if excl_step_cnt > 0 else ""
            inc_cnt = len(refs) - excl_step_cnt
            self.subtotal_label.setText(
                f"当前筛选：计入 {inc_cnt} 道工序{excl_note} | 合计 {tot_h:,.1f} h | 费用 ¥{tot_cost:,.2f}"
            )
            if 0 <= prev_row < len(refs):
                self.table.selectRow(prev_row)
        finally:
            self.table.setUpdatesEnabled(True)
            self._loading = False

    def _on_cell_changed(self, item: QTableWidgetItem) -> None:
        if self._loading or self._result is None:
            return
        r = item.row()
        c = item.column()
        if not (0 <= r < len(self._row_refs)):
            return
        ref = self._row_refs[r]
        updated = ref.step.model_copy(deep=True)
        txt = item.text().strip().replace("¥", "").replace(",", "")
        rates = self._result.rates

        try:
            if c == 5:
                if not txt:
                    raise ValueError("工序名称不能为空")
                updated.name = txt
            elif c == 6:
                if txt == "外协热处理":
                    updated.workcenter = "外协热处理"
                    updated.step_type = "subcontract_ht"
                    updated.equipment_code = None
                    updated.equipment = "外协热处理炉"
                    updated.setup_hours = 0.0
                    updated.run_hours_per_unit = 0.0
                    updated.custom_rate_rmb_h = None
                    if updated.fixed_cost_rmb is None:
                        updated.fixed_cost_rmb = round(updated.cost_rmb, 2)
                elif txt == "外协表面处理":
                    updated.workcenter = "外协表面处理"
                    updated.step_type = "subcontract_sf"
                    updated.equipment_code = None
                    updated.equipment = "外协发蓝槽 / 喷涂线"
                    updated.setup_hours = 0.0
                    updated.run_hours_per_unit = 0.0
                    updated.custom_rate_rmb_h = None
                    if updated.fixed_cost_rmb is None:
                        updated.fixed_cost_rmb = round(updated.cost_rmb, 2)
                else:
                    updated.workcenter = txt
                    updated.step_type = "inhouse"
                    updated.fixed_cost_rmb = None
                    cur_eq = rates.get_equipment(updated.equipment_code)
                    if cur_eq is None or cur_eq.workcenter != txt:
                        default_eq = rates.default_equipment_for_workcenter(txt)
                        if default_eq is not None:
                            updated.equipment_code = default_eq.code
                            updated.equipment = default_eq.name
                        else:
                            updated.equipment_code = None
                            updated.equipment = rates.get_workcenter(txt).equipment_label
                        updated.custom_rate_rmb_h = None
            elif c == 7 and updated.step_type == "inhouse":
                eq, ok = resolve_equipment_selection(item.text(), rates)
                if not ok:
                    raise ValueError(f"设备库中未找到设备：{item.text().strip()}")
                target_code = eq.code if eq is not None else None
                if target_code == updated.equipment_code and (eq is None or eq.workcenter == updated.workcenter):
                    canonical = format_equipment_cell_text(updated, rates)
                    if item.text() != canonical:
                        self._loading = True
                        try:
                            item.setText(canonical)
                        finally:
                            self._loading = False
                    return
                if eq is None:
                    updated.equipment_code = None
                    updated.equipment = rates.get_workcenter(updated.workcenter).equipment_label
                    updated.custom_rate_rmb_h = None
                else:
                    updated.equipment_code = eq.code
                    updated.equipment = eq.name
                    updated.workcenter = eq.workcenter
                    updated.custom_rate_rmb_h = None
            elif c == 8:
                updated.description = txt
            elif c == 9 and updated.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("准备分钟不能为负")
                updated.setup_hours = round(val / 60.0, 4)
            elif c == 10 and updated.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("单件分钟不能为负")
                updated.run_hours_per_unit = round(val / 60.0, 4)
            elif c == 12 and updated.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("费率不能为负")
                linked_eq = rates.get_equipment(updated.equipment_code)
                default_r = (
                    linked_eq.hourly_rate
                    if linked_eq is not None
                    else rates.get_workcenter(updated.workcenter).hourly_rate
                )
                updated.custom_rate_rmb_h = None if abs(val - default_r) < 0.05 else round(val, 2)
            elif c == 13 and updated.step_type != "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("外协工序费用不能为负")
                updated.fixed_cost_rmb = round(val, 2)
            else:
                return
        except ValueError as exc:
            QMessageBox.warning(self, "输入无效", f"请输入有效数值：{exc}")
            self._refresh_table()
            return

        self.step_edited.emit(ref.drawing_no, ref.step_index, updated)
