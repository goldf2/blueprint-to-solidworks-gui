"""Reusable single-part GB/T process step dialog and standalone editor widget."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mfg_quote import ALL_STEP_WORKCENTERS, CONFIG_DIR
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import PartItem, ProcessStep, ShopRatesConfig


class ProcessStepDialog(QDialog):
    """Modal editor dialog for adding or editing a single ProcessStep."""

    def __init__(self, step: Optional[ProcessStep] = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑工序" if step else "新增工序")
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.step_no_spin = QSpinBox()
        self.step_no_spin.setRange(1, 999)
        self.step_no_spin.setSingleStep(10)
        self.step_no_spin.setValue(step.step_no if step else 10)

        self.name_edit = QLineEdit(step.name if step else "")
        self.name_edit.setPlaceholderText("例如：精车内孔及V形槽")

        self.wc_combo = QComboBox()
        self.wc_combo.addItems(list(ALL_STEP_WORKCENTERS))
        if step and step.workcenter in ALL_STEP_WORKCENTERS:
            self.wc_combo.setCurrentText(step.workcenter)

        self.equip_edit = QLineEdit(step.equipment if step else "")
        self.equip_edit.setPlaceholderText("留空则自动匹配工作中心默认设备")

        self.desc_edit = QLineEdit(step.description if step else "")
        self.desc_edit.setPlaceholderText("工序内容、定位基准与检验要求")

        self.setup_spin = QDoubleSpinBox()
        self.setup_spin.setRange(0.0, 200.0)
        self.setup_spin.setDecimals(2)
        self.setup_spin.setSingleStep(0.1)
        self.setup_spin.setValue(step.setup_hours if step else 0.25)

        self.run_spin = QDoubleSpinBox()
        self.run_spin.setRange(0.0, 500.0)
        self.run_spin.setDecimals(2)
        self.run_spin.setSingleStep(0.1)
        self.run_spin.setValue(step.run_hours_per_unit if step else 0.5)

        self.fixed_cost_spin = QDoubleSpinBox()
        self.fixed_cost_spin.setRange(0.0, 500000.0)
        self.fixed_cost_spin.setDecimals(2)
        self.fixed_cost_spin.setValue(
            step.fixed_cost_rmb if (step and step.fixed_cost_rmb is not None) else (step.cost_rmb if step and step.step_type != "inhouse" else 0.0)
        )

        form.addRow("工序号:", self.step_no_spin)
        form.addRow("工序名称:", self.name_edit)
        form.addRow("工种:", self.wc_combo)
        form.addRow("设备型号:", self.equip_edit)
        form.addRow("工序内容:", self.desc_edit)
        form.addRow("准备工时 (h):", self.setup_spin)
        form.addRow("单件工时 (h):", self.run_spin)
        form.addRow("外协固定费 (元):", self.fixed_cost_spin)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, "校验失败", "工序名称不能为空。")
            return
        self.accept()

    def build_step(self) -> ProcessStep:
        wc = self.wc_combo.currentText()
        if wc == "外协热处理":
            return ProcessStep(
                step_no=self.step_no_spin.value(),
                name=self.name_edit.text().strip(),
                workcenter=wc,
                equipment=self.equip_edit.text().strip() or "外协热处理炉",
                description=self.desc_edit.text().strip(),
                step_type="subcontract_ht",
                fixed_cost_rmb=round(self.fixed_cost_spin.value(), 2),
            )
        if wc == "外协表面处理":
            return ProcessStep(
                step_no=self.step_no_spin.value(),
                name=self.name_edit.text().strip(),
                workcenter=wc,
                equipment=self.equip_edit.text().strip() or "外协发蓝槽 / 喷涂线",
                description=self.desc_edit.text().strip(),
                step_type="subcontract_sf",
                fixed_cost_rmb=round(self.fixed_cost_spin.value(), 2),
            )
        return ProcessStep(
            step_no=self.step_no_spin.value(),
            name=self.name_edit.text().strip(),
            workcenter=wc,
            equipment=self.equip_edit.text().strip(),
            description=self.desc_edit.text().strip(),
            step_type="inhouse",
            setup_hours=self.setup_spin.value(),
            run_hours_per_unit=self.run_spin.value(),
        )


class ProcessEditorWidget(QWidget):
    """Standalone single-part process step editor retained for API compatibility."""

    overrides_changed = Signal(dict)  # Dict[str, List[ProcessStep]]

    def __init__(
        self,
        config_dir: Optional[Path] = None,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
        rates: Optional[ShopRatesConfig] = None,
    ) -> None:
        super().__init__(parent)
        self.config_dir = config_dir or CONFIG_DIR
        self._parts_by_dno: Dict[str, PartItem] = {}
        self._overrides: Dict[str, List[ProcessStep]] = {}
        self._rates: ShopRatesConfig = rates or ShopRatesConfig.workshop_standard_rates()
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._updating = False

        self._build_ui()
        self.apply_theme(self._palette)

    def set_rates(self, rates: ShopRatesConfig) -> None:
        self._rates = rates
        self._refresh_current_table()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("当前零件:"))
        self.part_combo = QComboBox()
        self.part_combo.setMinimumWidth(340)
        self.part_combo.currentIndexChanged.connect(self._on_part_changed)
        top_row.addWidget(self.part_combo)

        self.mode_badge = QLabel("自动工艺路线")
        self.mode_badge.setObjectName("badgeAuto")
        top_row.addWidget(self.mode_badge)

        top_row.addStretch(1)
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("mutedLabel")
        top_row.addWidget(self.meta_label)
        root.addLayout(top_row)

        btn_row = QHBoxLayout()
        self.btn_add = QPushButton("新增工序")
        self.btn_add.setObjectName("primaryBtn")
        self.btn_edit = QPushButton("编辑选中工序")
        self.btn_del = QPushButton("删除工序")
        self.btn_del.setObjectName("dangerBtn")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        self.btn_reset = QPushButton("恢复自动工艺")
        self.btn_save = QPushButton("保存工艺配置")
        self.btn_save.setObjectName("successBtn")

        self.btn_add.clicked.connect(self._on_add_clicked)
        self.btn_edit.clicked.connect(self._on_edit_clicked)
        self.btn_del.clicked.connect(self._on_delete_clicked)
        self.btn_up.clicked.connect(lambda: self.move_step(self.steps_table.currentRow(), -1))
        self.btn_down.clicked.connect(lambda: self.move_step(self.steps_table.currentRow(), 1))
        self.btn_reset.clicked.connect(self.reset_current_part)
        self.btn_save.clicked.connect(self._on_save_clicked)

        for b in (
            self.btn_add,
            self.btn_edit,
            self.btn_del,
            self.btn_up,
            self.btn_down,
            self.btn_reset,
            self.btn_save,
        ):
            b.setIconSize(QSize(14, 14))
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

        self.steps_table = QTableWidget(0, 7)
        self.steps_table.setHorizontalHeaderLabels([
            "工序号",
            "工序名称",
            "工种/设备",
            "工步说明",
            "工时(h)",
            "工单价(元/h)",
            "工时价(元)",
        ])
        self.steps_table.setAlternatingRowColors(True)
        self.steps_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.steps_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.steps_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.steps_table.doubleClicked.connect(self._on_edit_clicked)
        hdr = self.steps_table.horizontalHeader()
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for col in (0, 1, 2, 4, 5, 6):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.steps_table, 1)

        self.summary_label = QLabel("")
        self.summary_label.setObjectName("accentLabel")
        root.addWidget(self.summary_label)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        fg = palette.text_secondary
        dis = palette.text_disabled
        white = "#ffffff"
        self.btn_add.setIcon(make_icon("plus", white, disabled_color=dis, size=14))
        self.btn_edit.setIcon(make_icon("wrench", fg, disabled_color=dis, size=14))
        self.btn_del.setIcon(make_icon("trash", white, disabled_color=dis, size=14))
        self.btn_up.setIcon(make_icon("arrow-up", fg, disabled_color=dis, size=14))
        self.btn_down.setIcon(make_icon("arrow-down", fg, disabled_color=dis, size=14))
        self.btn_reset.setIcon(make_icon("reset", fg, disabled_color=dis, size=14))
        self.btn_save.setIcon(make_icon("save", white, disabled_color=dis, size=14))

    def set_parts(
        self,
        parts: List[PartItem],
        overrides: Optional[Dict[str, List[ProcessStep]]] = None,
    ) -> None:
        current_dno = self.current_drawing_no()
        self._updating = True
        try:
            self._parts_by_dno = {p.drawing_no: p for p in parts}
            if overrides is not None:
                self._overrides = {
                    k: [s.model_copy(deep=True) for s in v] for k, v in overrides.items()
                }
            self.part_combo.clear()
            for p in parts:
                tag = " [已调整]" if p.drawing_no in self._overrides else ""
                self.part_combo.addItem(f"{p.drawing_no} — {p.name} ({p.qty}件){tag}", p.drawing_no)
            if current_dno and current_dno in self._parts_by_dno:
                idx = self.part_combo.findData(current_dno)
                if idx >= 0:
                    self.part_combo.setCurrentIndex(idx)
        finally:
            self._updating = False
        self._refresh_current_table()

    def current_drawing_no(self) -> Optional[str]:
        data = self.part_combo.currentData()
        return str(data) if data else None

    def select_part(self, drawing_no: str) -> None:
        idx = self.part_combo.findData(drawing_no)
        if idx >= 0:
            self.part_combo.setCurrentIndex(idx)

    def _on_part_changed(self) -> None:
        if not self._updating:
            self._refresh_current_table()

    def _refresh_current_table(self) -> None:
        dno = self.current_drawing_no()
        self.steps_table.setRowCount(0)
        if not dno or dno not in self._parts_by_dno:
            self.meta_label.setText("")
            self.summary_label.setText("")
            return

        part = self._parts_by_dno[dno]
        is_custom = dno in self._overrides
        self.mode_badge.setText("已人工调整" if is_custom else "自动工艺路线")
        self.mode_badge.setObjectName("badgeCustom" if is_custom else "badgeAuto")
        self.mode_badge.style().unpolish(self.mode_badge)
        self.mode_badge.style().polish(self.mode_badge)

        self.meta_label.setText(
            f"材料: {part.material} | 毛坯: {part.blank_spec} | 热处理: {part.heat_treatment or '无'} | 表面: {part.surface_finish or '无'}"
        )

        steps = part.process_steps
        self.steps_table.setRowCount(len(steps))
        for r, st in enumerate(steps):
            is_inhouse = st.step_type == "inhouse"
            wc_eq = f"{st.workcenter} / {st.equipment}" if st.equipment else st.workcenter
            eff_rate = st.effective_rate(self._rates) if is_inhouse else 0.0
            vals = [
                str(st.step_no),
                st.name,
                wc_eq,
                st.description,
                f"{st.total_hours:.2f}" if is_inhouse else "-",
                f"{eff_rate:.2f}" if is_inhouse else "外协",
                f"{st.cost_rmb:,.2f}",
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (0, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.steps_table.setItem(r, c, item)

        tot_h = part.total_process_hours
        mach_weld = part.machining_cost + part.welding_cost
        blended_rate = round(mach_weld / tot_h, 2) if tot_h > 0 else 0.0
        ht_sf = part.heat_treat_cost + part.surface_treat_cost
        self.summary_label.setText(
            f"材料成本：¥{part.material_cost:,.2f} | 工序总工时：{tot_h:.2f} h | "
            f"综合工单价：¥{blended_rate:,.2f}/h | 加工工时价：¥{mach_weld:,.2f} | "
            f"热/表外协：¥{ht_sf:,.2f} | 单件总成本：¥{part.unit_cost:,.2f} | "
            f"小计总成本：¥{part.batch_cost:,.2f}"
        )

    def _editable_steps_for_current(self) -> Optional[List[ProcessStep]]:
        dno = self.current_drawing_no()
        if not dno or dno not in self._parts_by_dno:
            return None
        if dno in self._overrides:
            return [s.model_copy(deep=True) for s in self._overrides[dno]]
        return [s.model_copy(deep=True) for s in self._parts_by_dno[dno].process_steps]

    def _commit_steps(
        self,
        dno: str,
        steps: List[ProcessStep],
        *,
        sort_by_step_no: bool = False,
        renumber: bool = False,
    ) -> None:
        if sort_by_step_no:
            steps = sorted(steps, key=lambda s: s.step_no)
        if renumber:
            for idx, st in enumerate(steps, start=1):
                st.step_no = idx * 10
        self._overrides[dno] = steps
        self.overrides_changed.emit({k: list(v) for k, v in self._overrides.items()})

    def add_step(self, step: ProcessStep) -> None:
        dno = self.current_drawing_no()
        steps = self._editable_steps_for_current()
        if dno is None or steps is None:
            return
        steps.append(step.model_copy(deep=True))
        self._commit_steps(dno, steps, sort_by_step_no=True, renumber=False)

    def update_step(self, row: int, step: ProcessStep) -> None:
        dno = self.current_drawing_no()
        steps = self._editable_steps_for_current()
        if dno is None or steps is None or not (0 <= row < len(steps)):
            return
        steps[row] = step.model_copy(deep=True)
        self._commit_steps(dno, steps, sort_by_step_no=True, renumber=False)

    def delete_step(self, row: int) -> None:
        dno = self.current_drawing_no()
        steps = self._editable_steps_for_current()
        if dno is None or steps is None or not (0 <= row < len(steps)):
            return
        if len(steps) <= 1:
            QMessageBox.warning(self, "无法删除", "零件至少需要保留 1 道工序。")
            return
        steps.pop(row)
        self._commit_steps(dno, steps, sort_by_step_no=False, renumber=False)

    def move_step(self, row: int, delta: int) -> None:
        dno = self.current_drawing_no()
        steps = self._editable_steps_for_current()
        if dno is None or steps is None:
            return
        target = row + delta
        if not (0 <= row < len(steps)) or not (0 <= target < len(steps)):
            return
        steps[row], steps[target] = steps[target], steps[row]
        self._commit_steps(dno, steps, sort_by_step_no=False, renumber=True)
        self.steps_table.selectRow(target)

    def reset_current_part(self) -> None:
        dno = self.current_drawing_no()
        if not dno:
            return
        if dno in self._overrides:
            del self._overrides[dno]
            self.overrides_changed.emit({k: list(v) for k, v in self._overrides.items()})

    def _on_add_clicked(self) -> None:
        steps = self._editable_steps_for_current()
        if steps is None:
            return
        next_no = (len(steps) + 1) * 10
        dlg = ProcessStepDialog(
            ProcessStep(step_no=next_no, name="", workcenter="铣削/CNC"),
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.add_step(dlg.build_step())

    def _on_edit_clicked(self) -> None:
        row = self.steps_table.currentRow()
        steps = self._editable_steps_for_current()
        if steps is None or not (0 <= row < len(steps)):
            return
        dlg = ProcessStepDialog(steps[row], parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.update_step(row, dlg.build_step())

    def _on_delete_clicked(self) -> None:
        row = self.steps_table.currentRow()
        if row >= 0:
            self.delete_step(row)

    def save_overrides(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "process_overrides.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            dno: [st.model_dump() for st in steps]
            for dno, steps in sorted(self._overrides.items())
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @staticmethod
    def load_overrides_file(path: Path) -> Dict[str, List[ProcessStep]]:
        if not path.exists():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"工艺覆写配置文件格式无效: {path}")
        loaded: Dict[str, List[ProcessStep]] = {}
        for dno, step_list in raw.items():
            if isinstance(step_list, list):
                loaded[str(dno)] = [ProcessStep.model_validate(s) for s in step_list]
        return loaded

    def _on_save_clicked(self) -> None:
        try:
            saved = self.save_overrides()
            QMessageBox.information(self, "保存成功", f"自定义工艺配置已保存至:\n{saved}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存工艺配置时出错:\n{exc}")
