"""Center+Right live human review, interactive blueprint viewer, and inline parameter/process editor for Tab 1."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mfg_quote import ALL_STEP_WORKCENTERS
from mfg_quote.gui.equipment_media import EquipmentImageZoomDialog, load_equipment_icon
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.image_viewer import BlueprintViewerWidget, BlueprintZoomDialog
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import (
    EquipmentPreset,
    PartItem,
    PartReviewOverride,
    ProcessStep,
    ShopRatesConfig,
)

__all__ = [
    "BlueprintZoomDialog",
    "DEFAULT_EQUIP_LABEL",
    "EquipmentComboDelegate",
    "PartReviewPanel",
    "WorkcenterComboDelegate",
    "format_equipment_cell_text",
    "resolve_equipment_selection",
]


DEFAULT_EQUIP_LABEL = "（按工种默认）"


def format_equipment_cell_text(step: ProcessStep, rates: ShopRatesConfig) -> str:
    """Format the 调用设备 cell text for step tables."""
    if step.step_type != "inhouse":
        return step.equipment
    if step.equipment_code:
        eq = rates.get_equipment(step.equipment_code)
        if eq is not None:
            return f"{eq.code} | {eq.name}"
    return DEFAULT_EQUIP_LABEL


def resolve_equipment_selection(
    raw_text: str, rates: ShopRatesConfig
) -> Tuple[Optional[EquipmentPreset], bool]:
    """Parse interactive combo text or programmatic equipment code into (preset_or_None, is_valid)."""
    txt = (raw_text or "").strip()
    if not txt or txt in (DEFAULT_EQUIP_LABEL, "按工种默认", "(按工种默认)"):
        return None, True
    head = txt.split("|", 1)[0].strip()
    eq = (
        rates.get_equipment(head)
        or rates.get_equipment(txt)
        or rates.find_equipment_by_name(txt)
    )
    if eq is not None:
        return eq, True
    return None, False


class EquipmentComboDelegate(QStyledItemDelegate):
    """Live QComboBox delegate listing （按工种默认） plus every saved EquipmentPreset."""

    def __init__(
        self,
        rates_provider: Callable[[], ShopRatesConfig],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._rates_provider = rates_provider

    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        combo.setIconSize(QSize(36, 27))
        combo.addItem(DEFAULT_EQUIP_LABEL, "")
        rates = self._rates_provider()
        for eq in rates.equipment_catalog:
            icon = load_equipment_icon(eq, 36, 27)
            label = f"{eq.code} | {eq.name} (¥{eq.hourly_rate:.0f}/h)"
            if not icon.isNull():
                combo.addItem(icon, label, eq.code)
            else:
                combo.addItem(label, eq.code)
        return combo

    def setEditorData(self, editor, index):
        if not isinstance(editor, QComboBox):
            return
        code = str(index.data(Qt.ItemDataRole.UserRole) or "").strip()
        if not code:
            eq, ok = resolve_equipment_selection(
                str(index.data(Qt.ItemDataRole.EditRole) or ""),
                self._rates_provider(),
            )
            code = eq.code if (ok and eq is not None) else ""
        pos = editor.findData(code)
        editor.setCurrentIndex(pos if pos >= 0 else 0)

    def setModelData(self, editor, model, index):
        if not isinstance(editor, QComboBox):
            return
        rates = self._rates_provider()
        chosen_code = str(editor.currentData() or "").strip()
        current_code = str(index.data(Qt.ItemDataRole.UserRole) or "").strip()
        if not current_code:
            cur_eq, cur_ok = resolve_equipment_selection(
                str(index.data(Qt.ItemDataRole.EditRole) or ""),
                rates,
            )
            current_code = cur_eq.code if (cur_ok and cur_eq is not None) else ""
        if chosen_code == current_code:
            return
        if not chosen_code:
            canonical_text = DEFAULT_EQUIP_LABEL
        else:
            eq = rates.get_equipment(chosen_code)
            canonical_text = f"{eq.code} | {eq.name}" if eq is not None else chosen_code
        model.setItemData(
            index,
            {
                Qt.ItemDataRole.EditRole: canonical_text,
                Qt.ItemDataRole.UserRole: chosen_code,
            },
        )


class WorkcenterComboDelegate(QStyledItemDelegate):
    """Lightweight inline QComboBox delegate for workcenter selection in step tables."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        combo.addItems(list(ALL_STEP_WORKCENTERS))
        return combo

    def setEditorData(self, editor, index):
        if isinstance(editor, QComboBox):
            current = str(index.data(Qt.ItemDataRole.EditRole) or "")
            pos = editor.findText(current)
            if pos >= 0:
                editor.setCurrentIndex(pos)

    def setModelData(self, editor, model, index):
        if isinstance(editor, QComboBox):
            chosen = editor.currentText()
            if chosen != str(index.data(Qt.ItemDataRole.EditRole) or ""):
                model.setData(index, chosen, Qt.ItemDataRole.EditRole)


class PartReviewPanel(QFrame):
    """Center+Right split workbench: interactive blueprint + inline steps (center) and specs/parameters/actions (right)."""

    override_updated = Signal(str, object)  # drawing_no, PartReviewOverride
    override_reset = Signal(str)  # drawing_no
    advance_next_unreviewed = Signal(str)  # current drawing_no
    save_requested = Signal()
    reuse_history_requested = Signal(str)  # current drawing_no
    export_part_requested = Signal(str)  # current drawing_no
    import_part_requested = Signal(str)  # current drawing_no
    print_card_requested = Signal(str)  # current drawing_no
    cost_inclusion_toggled = Signal(str, bool)  # drawing_no, included_in_cost

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("inspectorPanel")
        self.setMinimumWidth(520)

        self._part: Optional[PartItem] = None
        self._override: Optional[PartReviewOverride] = None
        self._rates: ShopRatesConfig = ShopRatesConfig.workshop_standard_rates()
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._loading = False
        self._process_only_mode = False
        self._current_step_equip_path: Optional[Path] = None
        self._current_step_equip_title: str = ""

        self._build_ui()
        self.apply_theme(self._palette)

    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        self.inner_splitter = QSplitter(Qt.Orientation.Horizontal)

        # === CENTER PANE (~60%): Interactive Blueprint Viewer (Top) + Inline Process Route Editor (Bottom) ===
        self.center_splitter = QSplitter(Qt.Orientation.Vertical)

        self.blueprint_viewer = BlueprintViewerWidget(
            allow_popout=True,
            empty_hint="请选择左侧零件查看蓝图",
            palette=self._palette,
            parent=self,
        )
        self.btn_zoom = self.blueprint_viewer.btn_popout
        self.center_splitter.addWidget(self.blueprint_viewer)

        steps_pane = QWidget()
        steps_lay = QVBoxLayout(steps_pane)
        steps_lay.setContentsMargins(0, 4, 0, 0)
        steps_lay.setSpacing(5)

        step_bar = QHBoxLayout()
        step_bar.setSpacing(4)

        step_title = QLabel("本件工艺路线")
        step_title.setObjectName("sectionHint")
        step_bar.addWidget(step_title)

        self.btn_add_step = QPushButton("新增")
        self.btn_add_step.setToolTip("新增一道空白工序")
        self.btn_add_from_preset = QPushButton("工序库")
        self.btn_add_from_preset.setObjectName("primaryBtn")
        self.btn_add_from_preset.setToolTip("从标准工序库选择模板并插入工序")
        self.btn_reuse_history = QPushButton("复用")
        self.btn_reuse_history.setToolTip("从跨项目历史工艺库检索相似零件并一键套用工艺路线")
        self.btn_del_step = QPushButton("删除")
        self.btn_del_step.setToolTip("删除当前选中的工序")
        self.btn_up_step = QPushButton("上移")
        self.btn_up_step.setToolTip("将当前工序上移一位")
        self.btn_down_step = QPushButton("下移")
        self.btn_down_step.setToolTip("将当前工序下移一位")
        self.btn_reset_steps = QPushButton("恢复")
        self.btn_reset_steps.setToolTip("恢复自动生成的工艺路线")

        self.btn_add_step.clicked.connect(self._on_add_step)
        self.btn_add_from_preset.clicked.connect(self._on_add_from_preset_clicked)
        self.btn_reuse_history.clicked.connect(self._on_reuse_history_clicked)
        self.btn_del_step.clicked.connect(self._on_del_step)
        self.btn_up_step.clicked.connect(lambda: self._move_step(-1))
        self.btn_down_step.clicked.connect(lambda: self._move_step(1))
        self.btn_reset_steps.clicked.connect(self._on_reset_steps_only)

        for b in (
            self.btn_add_step,
            self.btn_add_from_preset,
            self.btn_reuse_history,
            self.btn_del_step,
            self.btn_up_step,
            self.btn_down_step,
            self.btn_reset_steps,
        ):
            b.setProperty("compact", "true")
            b.setFixedHeight(26)
            b.setIconSize(QSize(13, 13))
            step_bar.addWidget(b)
        step_bar.addStretch(1)
        steps_lay.addLayout(step_bar)

        # Inline-Editable Process Steps Table (10 logical columns preserving delegates)
        self.steps_table = QTableWidget(0, 10)
        self.steps_table.setHorizontalHeaderLabels([
            "工序号",
            "工序名称",
            "工种",
            "调用设备",
            "准备(分)",
            "单件(分)",
            "工时(h)",
            "工单价(元/h)",
            "工时价(元)",
            "工步说明",
        ])
        self.steps_table.setAlternatingRowColors(True)
        self.steps_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.steps_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.steps_table.setItemDelegateForColumn(2, WorkcenterComboDelegate(self.steps_table))
        self.steps_table.setItemDelegateForColumn(
            3, EquipmentComboDelegate(lambda: self._rates, self.steps_table)
        )
        self.steps_table.itemChanged.connect(self._on_step_cell_changed)
        self.steps_table.itemSelectionChanged.connect(self._update_selected_step_equipment_preview)

        hdr = self.steps_table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setMinimumSectionSize(38)
        for c in (7, 8):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        for c, w in (
            (0, 48),
            (1, 108),
            (2, 68),
            (3, 122),
            (4, 58),
            (5, 58),
            (6, 56),
            (9, 124),
        ):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(c, w)
        # Visual order puts 工序号 | 工序名称 | 工种 | 调用设备 | 工步说明 | 工时(h) | 工单价(元/h) | 工时价(元) first
        for visual_pos, logical_col in enumerate((0, 1, 2, 3, 9, 6, 7, 8, 4, 5)):
            cur_visual = hdr.visualIndex(logical_col)
            if cur_visual != visual_pos:
                hdr.moveSection(cur_visual, visual_pos)
        steps_lay.addWidget(self.steps_table, 1)

        # Compact selected-step equipment preview strip
        self.step_equip_strip = QFrame()
        self.step_equip_strip.setObjectName("stepEquipStrip")
        eq_strip_lay = QHBoxLayout(self.step_equip_strip)
        eq_strip_lay.setContentsMargins(6, 4, 8, 4)
        eq_strip_lay.setSpacing(8)

        self.step_equip_thumb_btn = QPushButton("无图")
        self.step_equip_thumb_btn.setObjectName("stepEquipThumbBtn")
        self.step_equip_thumb_btn.setFixedSize(64, 48)
        self.step_equip_thumb_btn.setIconSize(QSize(56, 42))
        self.step_equip_thumb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.step_equip_thumb_btn.setEnabled(False)
        self.step_equip_thumb_btn.clicked.connect(self._on_zoom_step_equip_clicked)
        eq_strip_lay.addWidget(self.step_equip_thumb_btn)

        self.step_equip_info_lbl = QLabel("请选择工序查看调用设备与机时标准")
        self.step_equip_info_lbl.setWordWrap(True)
        self.step_equip_info_lbl.setObjectName("sectionHint")
        eq_strip_lay.addWidget(self.step_equip_info_lbl, 1)
        steps_lay.addWidget(self.step_equip_strip)

        self.center_splitter.addWidget(steps_pane)
        self.center_splitter.setStretchFactor(0, 48)
        self.center_splitter.setStretchFactor(1, 52)
        self.center_splitter.setSizes([340, 370])

        self.inner_splitter.addWidget(self.center_splitter)

        # === RIGHT PANE (~40%, min 300px: scrollable inspector + pinned action footer) ===
        self.right_pane = QWidget()
        self.right_pane.setMinimumWidth(300)
        right_pane_lay = QVBoxLayout(self.right_pane)
        right_pane_lay.setContentsMargins(0, 0, 0, 0)
        right_pane_lay.setSpacing(6)

        self.right_scroll = QScrollArea()
        self.right_scroll.setWidgetResizable(True)
        self.right_scroll.setMinimumWidth(0)
        self.right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.right_scroll.setFrameShape(QFrame.Shape.NoFrame)

        right_content = QWidget()
        right_lay = QVBoxLayout(right_content)
        right_lay.setContentsMargins(4, 2, 4, 4)
        right_lay.setSpacing(8)

        # Header row: Title + Status Badge
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(6)
        self.title_label = QLabel("请选择左侧零件进行人工复审与调参")
        self.title_label.setObjectName("panelTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setWordWrap(True)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        hdr_row.addWidget(self.title_label, 1)

        self.status_badge = QLabel("待复审")
        self.status_badge.setObjectName("badgePending")
        self.status_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        hdr_row.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignTop)
        right_lay.addLayout(hdr_row)

        self.chk_include_in_cost = QCheckBox("计入当前方案总成本")
        self.chk_include_in_cost.setChecked(True)
        self.chk_include_in_cost.setEnabled(False)
        self.chk_include_in_cost.setToolTip("取消勾选后，本零件不计入当前核算方案的总成本、工时与排程（仍保留独立工艺与参考成本）")
        self.chk_include_in_cost.toggled.connect(self._on_cost_inclusion_toggled)
        right_lay.addWidget(self.chk_include_in_cost)

        # Part Summary GroupBox
        summary_box = QGroupBox("零件摘要")
        sum_lay = QVBoxLayout(summary_box)
        sum_lay.setContentsMargins(8, 10, 8, 8)
        self.meta_label = QLabel("")
        self.meta_label.setMinimumWidth(0)
        self.meta_label.setWordWrap(True)
        self.meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.meta_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        sum_lay.addWidget(self.meta_label)
        right_lay.addWidget(summary_box)

        # Quick Parameter Overrides GroupBox (clean 1-field-per-row QFormLayout)
        self.param_box = QGroupBox("快捷核价调参")
        pform = QFormLayout(self.param_box)
        pform.setContentsMargins(8, 10, 8, 8)
        pform.setHorizontalSpacing(10)
        pform.setVerticalSpacing(6)
        pform.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.blank_wt_spin = QDoubleSpinBox()
        self.blank_wt_spin.setRange(0.0, 10000.0)
        self.blank_wt_spin.setDecimals(3)
        self.blank_wt_spin.setSingleStep(0.1)
        self.blank_wt_spin.setSuffix(" kg")
        self.blank_wt_spin.setKeyboardTracking(False)

        self.mat_price_spin = QDoubleSpinBox()
        self.mat_price_spin.setRange(0.0, 500.0)
        self.mat_price_spin.setDecimals(2)
        self.mat_price_spin.setSingleStep(0.5)
        self.mat_price_spin.setSuffix(" 元/kg")
        self.mat_price_spin.setKeyboardTracking(False)

        self.ht_cost_spin = QDoubleSpinBox()
        self.ht_cost_spin.setRange(0.0, 200000.0)
        self.ht_cost_spin.setDecimals(2)
        self.ht_cost_spin.setSingleStep(10.0)
        self.ht_cost_spin.setSuffix(" 元")
        self.ht_cost_spin.setKeyboardTracking(False)

        self.sf_cost_spin = QDoubleSpinBox()
        self.sf_cost_spin.setRange(0.0, 200000.0)
        self.sf_cost_spin.setDecimals(2)
        self.sf_cost_spin.setSingleStep(10.0)
        self.sf_cost_spin.setSuffix(" 元")
        self.sf_cost_spin.setKeyboardTracking(False)

        self.extra_cost_spin = QDoubleSpinBox()
        self.extra_cost_spin.setRange(0.0, 500000.0)
        self.extra_cost_spin.setDecimals(2)
        self.extra_cost_spin.setSingleStep(20.0)
        self.extra_cost_spin.setSuffix(" 元")
        self.extra_cost_spin.setKeyboardTracking(False)

        self.note_edit = QLineEdit()
        self.note_edit.setMinimumWidth(0)
        self.note_edit.setPlaceholderText("复审意见、外协报价依据或工装说明...")

        pform.addRow("毛坯单重:", self.blank_wt_spin)
        pform.addRow("材料单价:", self.mat_price_spin)
        pform.addRow("热处理费:", self.ht_cost_spin)
        pform.addRow("表面处理费:", self.sf_cost_spin)
        pform.addRow("其他/工装费:", self.extra_cost_spin)
        pform.addRow("复审备注:", self.note_edit)
        right_lay.addWidget(self.param_box)

        self.blank_wt_spin.valueChanged.connect(lambda v: self._on_param_edited("blank_weight", v))
        self.mat_price_spin.valueChanged.connect(lambda v: self._on_param_edited("material_price", v))
        self.ht_cost_spin.valueChanged.connect(lambda v: self._on_param_edited("heat_treat", v))
        self.sf_cost_spin.valueChanged.connect(lambda v: self._on_param_edited("surface_treat", v))
        self.extra_cost_spin.valueChanged.connect(lambda v: self._on_param_edited("extra_cost", v))
        self.note_edit.editingFinished.connect(self._on_note_finished)

        # Live Cost Summary Card
        self.cost_summary_card = QFrame()
        self.cost_summary_card.setObjectName("summaryCard")
        card_lay = QVBoxLayout(self.cost_summary_card)
        card_lay.setContentsMargins(10, 8, 10, 8)
        card_lay.setSpacing(4)
        card_cap = QLabel("实时成本核算汇总")
        card_cap.setObjectName("kpiTitle")
        card_lay.addWidget(card_cap)
        self.cost_summary_label = QLabel("")
        self.cost_summary_label.setObjectName("accentLabel")
        self.cost_summary_label.setMinimumWidth(0)
        self.cost_summary_label.setWordWrap(True)
        self.cost_summary_lbl = self.cost_summary_label
        card_lay.addWidget(self.cost_summary_label)
        right_lay.addWidget(self.cost_summary_card)

        right_lay.addStretch(1)
        self.right_scroll.setWidget(right_content)
        right_pane_lay.addWidget(self.right_scroll, 1)

        # Pinned Action Footer (always visible below scroll area in both modes & 1280x760)
        self.action_footer = QFrame()
        self.action_footer.setObjectName("reviewActionFooter")
        footer_lay = QVBoxLayout(self.action_footer)
        footer_lay.setContentsMargins(4, 4, 4, 2)
        footer_lay.setSpacing(6)

        # Review Action Buttons (2x2 grid, compact padding & SVG icons)
        act_grid = QGridLayout()
        act_grid.setSpacing(6)
        self.btn_confirm_next = QPushButton("已复审并下一件")
        self.btn_confirm_next.setObjectName("successBtn")
        self.btn_flag = QPushButton("存疑待核")
        self.btn_reset_all = QPushButton("重置调参")
        self.btn_save = QPushButton("保存进度")
        self.btn_save.setObjectName("primaryBtn")

        self.btn_confirm_next.clicked.connect(self.confirm_and_next)
        self.btn_flag.clicked.connect(self.mark_flagged)
        self.btn_reset_all.clicked.connect(self.reset_part_override)
        self.btn_save.clicked.connect(self.save_requested.emit)

        for b in (self.btn_confirm_next, self.btn_flag, self.btn_reset_all, self.btn_save):
            b.setProperty("compact", "true")
            b.setFixedHeight(30)
            b.setIconSize(QSize(13, 13))

        act_grid.addWidget(self.btn_confirm_next, 0, 0)
        act_grid.addWidget(self.btn_flag, 0, 1)
        act_grid.addWidget(self.btn_reset_all, 1, 0)
        act_grid.addWidget(self.btn_save, 1, 1)
        footer_lay.addLayout(act_grid)

        # Single-part Export / Import / Printable Card Row
        io_row = QHBoxLayout()
        io_row.setSpacing(4)
        self.btn_export_part = QPushButton("导出本件明细")
        self.btn_export_part.setToolTip("导出当前零件的工艺明细与成本（.xlsx / .json）")
        self.btn_import_part = QPushButton("导入本件明细")
        self.btn_import_part.setToolTip("从单个 .xlsx / .json 文件导入当前零件工艺明细")
        self.btn_print_card = QPushButton("打印工艺卡")
        self.btn_print_card.setToolTip("生成当前零件 A4 横向 GB/T 供打印工艺过程卡（.pdf / .html）")
        self.btn_export_part.clicked.connect(
            lambda: self.export_part_requested.emit(self._part.drawing_no) if self._part is not None else None
        )
        self.btn_import_part.clicked.connect(
            lambda: self.import_part_requested.emit(self._part.drawing_no) if self._part is not None else None
        )
        self.btn_print_card.clicked.connect(
            lambda: self.print_card_requested.emit(self._part.drawing_no) if self._part is not None else None
        )
        for b in (self.btn_export_part, self.btn_import_part, self.btn_print_card):
            b.setProperty("compact", "true")
            b.setFixedHeight(28)
            b.setIconSize(QSize(13, 13))
            io_row.addWidget(b, 1)
        footer_lay.addLayout(io_row)

        right_pane_lay.addWidget(self.action_footer, 0)
        self.inner_splitter.addWidget(self.right_pane)

        self.inner_splitter.setStretchFactor(0, 6)
        self.inner_splitter.setStretchFactor(1, 4)
        self.inner_splitter.setSizes([660, 380])

        outer.addWidget(self.inner_splitter, 1)

    def apply_theme(self, palette: ThemePalette) -> None:
        """Update blueprint viewer, toolbar/action SVG icons, and step row tints for active theme."""
        self._palette = palette
        self.blueprint_viewer.apply_theme(palette)

        fg = palette.text_secondary
        dis = palette.text_disabled
        white = "#ffffff"

        self.btn_add_step.setIcon(make_icon("plus", fg, disabled_color=dis, size=13))
        self.btn_add_from_preset.setIcon(make_icon("list", white, disabled_color=dis, size=13))
        self.btn_reuse_history.setIcon(make_icon("history", fg, disabled_color=dis, size=13))
        self.btn_del_step.setIcon(make_icon("trash", fg, disabled_color=dis, size=13))
        self.btn_up_step.setIcon(make_icon("arrow-up", fg, disabled_color=dis, size=13))
        self.btn_down_step.setIcon(make_icon("arrow-down", fg, disabled_color=dis, size=13))
        self.btn_reset_steps.setIcon(make_icon("reset", fg, disabled_color=dis, size=13))

        self.btn_confirm_next.setIcon(make_icon("check", white, disabled_color=dis, size=13))
        self.btn_flag.setIcon(make_icon("alert", fg, disabled_color=dis, size=13))
        self.btn_reset_all.setIcon(make_icon("reset", fg, disabled_color=dis, size=13))
        self.btn_save.setIcon(make_icon("save", white, disabled_color=dis, size=13))
        self.btn_export_part.setIcon(make_icon("export", fg, disabled_color=dis, size=13))
        self.btn_import_part.setIcon(make_icon("import", fg, disabled_color=dis, size=13))
        self.btn_print_card.setIcon(make_icon("file-spreadsheet", fg, disabled_color=dis, size=13))

        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

        if self._part is not None:
            self._restyle_step_rows()

    def _restyle_step_rows(self) -> None:
        if self._part is None:
            return
        p = self._palette
        prev = self._loading
        self._loading = True
        try:
            for r, st in enumerate(self._part.process_steps):
                if r >= self.steps_table.rowCount():
                    break
                for c in range(self.steps_table.columnCount()):
                    item = self.steps_table.item(r, c)
                    if item is None:
                        continue
                    editable = bool(item.flags() & Qt.ItemFlag.ItemIsEditable)
                    if not editable:
                        item.setForeground(QColor(p.text_muted))
                    else:
                        item.setForeground(QColor(p.text))
                    if st.step_type == "subcontract_ht":
                        item.setBackground(QColor(p.subcontract_ht_bg))
                    elif st.step_type == "subcontract_sf":
                        item.setBackground(QColor(p.subcontract_sf_bg))
        finally:
            self._loading = prev

    def set_part(
        self,
        part: Optional[PartItem],
        override: Optional[PartReviewOverride],
        rates: ShopRatesConfig,
    ) -> None:
        prev_dno = self._part.drawing_no if self._part is not None else None
        prev_step_row = self.steps_table.currentRow()
        self._loading = True
        try:
            self._part = part
            self._override = override.model_copy(deep=True) if override is not None else None
            self._rates = rates
            p = self._palette

            if part is None:
                self.title_label.setText("请选择左侧零件进行人工复审与调参")
                self._apply_status_badge("待复审")
                self.chk_include_in_cost.blockSignals(True)
                self.chk_include_in_cost.setChecked(True)
                self.chk_include_in_cost.setEnabled(False)
                self.chk_include_in_cost.blockSignals(False)
                self.blueprint_viewer.set_image(None, title="", rotation_deg=0)
                self.meta_label.setText("")
                self.steps_table.setRowCount(0)
                self.cost_summary_label.setText("")
                self._update_selected_step_equipment_preview()
                return

            self.title_label.setText(f"{part.drawing_no} — {part.name} ({part.category} / {part.material})")
            self._apply_status_badge(part.review_status)
            self.chk_include_in_cost.blockSignals(True)
            self.chk_include_in_cost.setChecked(bool(part.included_in_cost))
            self.chk_include_in_cost.setEnabled(True)
            self.chk_include_in_cost.blockSignals(False)

            # Update interactive blueprint viewer (preserve user rotation if staying on same part & image)
            new_img_path = str(part.upright_image or "").strip()
            same_part_same_img = (
                prev_dno == part.drawing_no
                and new_img_path == self.blueprint_viewer.current_image_path()
            )
            if not same_part_same_img:
                self.blueprint_viewer.set_image(
                    new_img_path or None,
                    title=f"{part.drawing_no} {part.name}",
                    rotation_deg=0,
                )

            # Spec metadata summary
            pw_line = f"\n焊后特征：{part.post_weld_deferred_notes}" if part.has_post_weld_deferred_features else ""
            meta_lines = [
                f"模块：{part.module} | 批次件数：{part.qty * rates.batch_sets} 件",
                f"净重(原表/核验)：{part.nominal_weight_kg:.3f} / {part.effective_weight_kg:.3f} kg",
                f"毛坯规格：{part.blank_spec}",
                f"热处理：{part.heat_treatment or '无'} | 表面处理：{part.surface_finish or '无'}",
                f"粗糙度：{part.roughness} | 公差：{part.tolerances or 'GB/T 1804-m'}",
                f"特征：{part.features_summary or '-'}{pw_line}",
            ]
            self.meta_label.setText("\n".join(meta_lines))

            # Parameter spinboxes
            self.blank_wt_spin.setValue(part.blank_weight_kg)
            self.mat_price_spin.setValue(part.material_unit_price)
            self.ht_cost_spin.setValue(part.heat_treat_cost)
            self.sf_cost_spin.setValue(part.surface_treat_cost)
            self.extra_cost_spin.setValue(part.extra_cost_rmb)
            self.note_edit.setText(part.reviewer_note)

            # Inline-editable steps table (10 columns)
            self.steps_table.setRowCount(len(part.process_steps))
            for r, st in enumerate(part.process_steps):
                is_inhouse = st.step_type == "inhouse"
                eff_rate = st.effective_rate(rates)
                eq_display = format_equipment_cell_text(st, rates)
                row_texts = [
                    str(st.step_no),
                    st.name,
                    st.workcenter,
                    eq_display,
                    f"{st.setup_minutes:.1f}" if is_inhouse else "0.0",
                    f"{st.run_minutes_per_unit:.1f}" if is_inhouse else "0.0",
                    f"{st.total_hours:.2f}" if is_inhouse else "0.00",
                    f"{eff_rate:.1f}" if is_inhouse else "-",
                    f"{st.cost_rmb:.2f}",
                    st.description,
                ]
                for c, txt in enumerate(row_texts):
                    item = QTableWidgetItem(txt)
                    if c in (0, 4, 5, 6, 7, 8):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if c == 3 and is_inhouse:
                        item.setData(Qt.ItemDataRole.UserRole, st.equipment_code or "")
                        linked_eq = rates.get_equipment(st.equipment_code)
                        if linked_eq is not None:
                            item.setToolTip(
                                f"{linked_eq.code} | {linked_eq.name} (¥{linked_eq.hourly_rate:.1f}/h)\n{linked_eq.notes}"
                            )
                        else:
                            item.setToolTip(f"按工种默认：{st.equipment} (¥{eff_rate:.1f}/h)")

                    editable = False
                    if c in (0, 1, 2, 9):
                        editable = True
                    elif is_inhouse and c in (3, 4, 5, 7):
                        editable = True
                    elif not is_inhouse and c == 8:
                        editable = True

                    if not editable:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        item.setForeground(QColor(p.text_muted))
                    if st.step_type == "subcontract_ht":
                        item.setBackground(QColor(p.subcontract_ht_bg))
                    elif st.step_type == "subcontract_sf":
                        item.setBackground(QColor(p.subcontract_sf_bg))
                    self.steps_table.setItem(r, c, item)

            self._refresh_cost_summary_label()
            if part.process_steps:
                if prev_dno == part.drawing_no and 0 <= prev_step_row < len(part.process_steps):
                    target_step_row = prev_step_row
                else:
                    target_step_row = 0
                self.steps_table.selectRow(target_step_row)
        finally:
            self._loading = False
        self._update_selected_step_equipment_preview()

    def set_process_only_mode(self, enabled: bool) -> None:
        """Toggle process-only display hiding monetary columns and cost summary cards."""
        self._process_only_mode = bool(enabled)
        self.steps_table.setColumnHidden(7, self._process_only_mode)
        self.steps_table.setColumnHidden(8, self._process_only_mode)
        self.param_box.setVisible(not self._process_only_mode)
        self._refresh_cost_summary_label()
        self._update_selected_step_equipment_preview()

    def _refresh_cost_summary_label(self) -> None:
        part = self._part
        if part is None:
            self.cost_summary_label.setText("")
            return
        tot_h = part.total_process_hours
        mach_weld = part.machining_cost + part.welding_cost
        blended_rate = round(mach_weld / tot_h, 2) if tot_h > 0 else 0.0
        ht_sf = part.heat_treat_cost + part.surface_treat_cost
        if self._process_only_mode:
            self.cost_summary_label.setText(
                f"当前模式：仅看加工工艺（隐藏金额报价）\n"
                f"工序数量：{len(part.process_steps)} 道  |  工序总工时：{tot_h:.2f} h"
            )
            return
        excl_prefix = "" if part.included_in_cost else "【当前方案不计入总成本 — 以下为独立参考成本】\n"
        self.cost_summary_label.setText(
            f"{excl_prefix}"
            f"材料成本：¥{part.material_cost:,.2f}  |  工序总工时：{tot_h:.2f} h  |  "
            f"综合工单价：¥{blended_rate:,.2f}/h\n"
            f"加工工时价：¥{mach_weld:,.2f}  |  热/表外协：¥{ht_sf:,.2f}  |  "
            f"其他：¥{part.extra_cost_rmb:,.2f}\n"
            f"单件总成本：¥{part.unit_cost:,.2f}  |  小计总成本：¥{part.batch_cost:,.2f}"
        )

    def _on_cost_inclusion_toggled(self, checked: bool) -> None:
        if self._loading or self._part is None:
            return
        self.cost_inclusion_toggled.emit(self._part.drawing_no, bool(checked))

    def _apply_status_badge(self, status: str) -> None:
        obj_map = {
            "待复审": "badgePending",
            "已复审": "badgeReviewed",
            "已调整": "badgeAdjusted",
            "存疑待核": "badgeFlagged",
        }
        self.status_badge.setText(status)
        self.status_badge.setObjectName(obj_map.get(status, "badgePending"))
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

    def _ensure_override(self) -> PartReviewOverride:
        if self._override is None:
            self._override = PartReviewOverride()
        return self._override

    def _emit_override(self, ov: PartReviewOverride) -> None:
        if self._part is None:
            return
        self._override = ov
        self.override_updated.emit(self._part.drawing_no, ov.model_copy(deep=True))

    def _on_param_edited(self, field: str, val: float) -> None:
        if self._loading or self._part is None:
            return
        ov = self._ensure_override()
        if field == "blank_weight":
            ov.blank_weight_override_kg = round(val, 4)
        elif field == "material_price":
            ov.material_price_override = round(val, 3)
        elif field == "heat_treat":
            ov.heat_treat_cost_override = round(val, 2)
            if ov.custom_steps:
                for st in ov.custom_steps:
                    if st.step_type == "subcontract_ht":
                        st.fixed_cost_rmb = None
        elif field == "surface_treat":
            ov.surface_treat_cost_override = round(val, 2)
            if ov.custom_steps:
                for st in ov.custom_steps:
                    if st.step_type == "subcontract_sf":
                        st.fixed_cost_rmb = None
        elif field == "extra_cost":
            ov.extra_cost_rmb = round(val, 2)

        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)

    def current_drawing_no(self) -> Optional[str]:
        return self._part.drawing_no if self._part is not None else None

    def collect_pending_edit(self) -> Optional[Tuple[str, PartReviewOverride]]:
        """Collect any uncommitted spinbox or reviewer-note edits for the current part without emitting."""
        if self._loading or self._part is None:
            return None

        prev_loading = self._loading
        self._loading = True
        try:
            for sp in (
                self.blank_wt_spin,
                self.mat_price_spin,
                self.ht_cost_spin,
                self.sf_cost_spin,
                self.extra_cost_spin,
            ):
                sp.interpretText()
        finally:
            self._loading = prev_loading

        part = self._part
        ov = self._override.model_copy(deep=True) if self._override is not None else PartReviewOverride()
        dirty = False

        bw = self.blank_wt_spin.value()
        if abs(bw - part.blank_weight_kg) > 1e-4:
            ov.blank_weight_override_kg = round(bw, 4)
            dirty = True

        mp = self.mat_price_spin.value()
        if abs(mp - part.material_unit_price) > 1e-3:
            ov.material_price_override = round(mp, 3)
            dirty = True

        ht = self.ht_cost_spin.value()
        if abs(ht - part.heat_treat_cost) > 0.005:
            ov.heat_treat_cost_override = round(ht, 2)
            if ov.custom_steps:
                for st in ov.custom_steps:
                    if st.step_type == "subcontract_ht":
                        st.fixed_cost_rmb = None
            dirty = True

        sf = self.sf_cost_spin.value()
        if abs(sf - part.surface_treat_cost) > 0.005:
            ov.surface_treat_cost_override = round(sf, 2)
            if ov.custom_steps:
                for st in ov.custom_steps:
                    if st.step_type == "subcontract_sf":
                        st.fixed_cost_rmb = None
            dirty = True

        ex = self.extra_cost_spin.value()
        if abs(ex - part.extra_cost_rmb) > 0.005:
            ov.extra_cost_rmb = round(ex, 2)
            dirty = True

        new_note = self.note_edit.text().strip()
        if new_note != part.reviewer_note:
            ov.reviewer_note = new_note
            dirty = True

        if not dirty:
            return None
        if ov.review_status == "待复审" and not ov.is_empty_default():
            ov.review_status = "已调整"
        return part.drawing_no, ov

    def flush_pending_edits(self) -> bool:
        """Commit any uncommitted spinbox or reviewer-note edits for the current part."""
        pending = self.collect_pending_edit()
        if pending is None:
            return False
        dno, ov = pending
        self._override = ov
        self.override_updated.emit(dno, ov.model_copy(deep=True))
        return True

    def _on_note_finished(self) -> None:
        if self._loading or self._part is None:
            return
        new_note = self.note_edit.text().strip()
        if new_note == self._part.reviewer_note:
            return
        ov = self._ensure_override()
        ov.reviewer_note = new_note
        if ov.review_status == "待复审" and new_note:
            ov.review_status = "已调整"
        self._emit_override(ov)

    def _editable_steps(self) -> Optional[List[ProcessStep]]:
        # Always copy from rendered part.process_steps (single source of truth matching UI row indices 1:1)
        if self._part is None:
            return None
        return [s.model_copy(deep=True) for s in self._part.process_steps]

    def _on_step_cell_changed(self, item: QTableWidgetItem) -> None:
        if self._loading or self._part is None:
            return
        row = item.row()
        col = item.column()
        steps = self._editable_steps()
        if steps is None or not (0 <= row < len(steps)):
            return

        st = steps[row]
        old_step_type = st.step_type
        txt = item.text().strip().replace("¥", "").replace(",", "")
        ov = self._ensure_override()

        try:
            if col == 0:
                sno = int(float(txt))
                if sno < 1:
                    raise ValueError("工序号必须 >= 1")
                st.step_no = sno
                steps.sort(key=lambda s: s.step_no)
            elif col == 1:
                if not txt:
                    raise ValueError("工序名称不能为空")
                st.name = txt
            elif col == 2:
                if txt == "外协热处理":
                    st.workcenter = "外协热处理"
                    st.step_type = "subcontract_ht"
                    st.equipment_code = None
                    st.equipment = "外协热处理炉"
                    st.setup_hours = 0.0
                    st.run_hours_per_unit = 0.0
                    st.custom_rate_rmb_h = None
                    if st.fixed_cost_rmb is None:
                        st.fixed_cost_rmb = round(st.cost_rmb, 2)
                elif txt == "外协表面处理":
                    st.workcenter = "外协表面处理"
                    st.step_type = "subcontract_sf"
                    st.equipment_code = None
                    st.equipment = "外协发蓝槽 / 喷涂线"
                    st.setup_hours = 0.0
                    st.run_hours_per_unit = 0.0
                    st.custom_rate_rmb_h = None
                    if st.fixed_cost_rmb is None:
                        st.fixed_cost_rmb = round(st.cost_rmb, 2)
                else:
                    st.workcenter = txt
                    st.step_type = "inhouse"
                    st.fixed_cost_rmb = None
                    cur_eq = self._rates.get_equipment(st.equipment_code)
                    if cur_eq is None or cur_eq.workcenter != txt:
                        default_eq = self._rates.default_equipment_for_workcenter(txt)
                        if default_eq is not None:
                            st.equipment_code = default_eq.code
                            st.equipment = default_eq.name
                        else:
                            st.equipment_code = None
                            st.equipment = self._rates.get_workcenter(txt).equipment_label
                        st.custom_rate_rmb_h = None
                    if old_step_type == "subcontract_ht" and not any(
                        s.step_type == "subcontract_ht" for s in steps
                    ):
                        ov.heat_treat_cost_override = 0.0
                    elif old_step_type == "subcontract_sf" and not any(
                        s.step_type == "subcontract_sf" for s in steps
                    ):
                        ov.surface_treat_cost_override = 0.0
            elif col == 3 and st.step_type == "inhouse":
                eq, ok = resolve_equipment_selection(item.text(), self._rates)
                if not ok:
                    raise ValueError(f"设备库中未找到设备：{item.text().strip()}")
                target_code = eq.code if eq is not None else None
                if target_code == st.equipment_code and (eq is None or eq.workcenter == st.workcenter):
                    canonical = format_equipment_cell_text(st, self._rates)
                    if item.text() != canonical:
                        self._loading = True
                        try:
                            item.setText(canonical)
                        finally:
                            self._loading = False
                    return
                if eq is None:
                    st.equipment_code = None
                    st.equipment = self._rates.get_workcenter(st.workcenter).equipment_label
                    st.custom_rate_rmb_h = None
                else:
                    st.equipment_code = eq.code
                    st.equipment = eq.name
                    st.workcenter = eq.workcenter
                    st.custom_rate_rmb_h = None
            elif col == 4 and st.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("准备分钟不能为负")
                st.setup_hours = round(val / 60.0, 4)
            elif col == 5 and st.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("单件分钟不能为负")
                st.run_hours_per_unit = round(val / 60.0, 4)
            elif col == 7 and st.step_type == "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("费率不能为负")
                linked_eq = self._rates.get_equipment(st.equipment_code)
                default_r = (
                    linked_eq.hourly_rate
                    if linked_eq is not None
                    else self._rates.get_workcenter(st.workcenter).hourly_rate
                )
                st.custom_rate_rmb_h = None if abs(val - default_r) < 0.05 else round(val, 2)
            elif col == 8 and st.step_type != "inhouse":
                val = float(txt)
                if val < 0:
                    raise ValueError("外协工序费用不能为负")
                st.fixed_cost_rmb = round(val, 2)
                if st.step_type == "subcontract_ht":
                    ov.heat_treat_cost_override = None
                elif st.step_type == "subcontract_sf":
                    ov.surface_treat_cost_override = None
            elif col == 9:
                st.description = txt
            else:
                return
        except ValueError as exc:
            QMessageBox.warning(self, "输入无效", f"请输入有效数值：{exc}")
            self.set_part(self._part, self._override, self._rates)
            return

        ov.custom_steps = steps
        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)

    def set_rates(self, rates: ShopRatesConfig) -> None:
        """Keep the panel's active ShopRatesConfig (equipment & standard operation presets) up to date."""
        self._rates = rates
        self._update_selected_step_equipment_preview()

    def _update_selected_step_equipment_preview(self) -> None:
        self._current_step_equip_path = None
        self._current_step_equip_title = ""

        if self._part is None or not self._part.process_steps:
            self.step_equip_thumb_btn.setIcon(QIcon())
            self.step_equip_thumb_btn.setText("无图")
            self.step_equip_thumb_btn.setEnabled(False)
            self.step_equip_thumb_btn.setToolTip("")
            self.step_equip_info_lbl.setText("请选择工序查看调用设备与机时标准")
            return

        row = self.steps_table.currentRow()
        if not (0 <= row < len(self._part.process_steps)):
            row = 0
        st = self._part.process_steps[row]

        if st.step_type != "inhouse":
            self.step_equip_thumb_btn.setIcon(QIcon())
            self.step_equip_thumb_btn.setText("外协")
            self.step_equip_thumb_btn.setEnabled(False)
            self.step_equip_thumb_btn.setToolTip("外协工序无车间自制设备实景图")
            self.step_equip_info_lbl.setText(
                f"工序 {st.step_no}「{st.name}」为外协工序：{st.equipment or st.workcenter}"
                + ("" if self._process_only_mode else f"（外协定额 ¥{st.cost_rmb:,.2f}）")
            )
            return

        eq = self._rates.get_equipment(st.equipment_code) if st.equipment_code else None
        if eq is not None:
            icon = load_equipment_icon(eq, 56, 42)
            resolved = eq.resolve_image_path()
            if not icon.isNull() and resolved is not None:
                self._current_step_equip_path = resolved
                self._current_step_equip_title = f"{eq.code} {eq.name}"
                self.step_equip_thumb_btn.setIcon(icon)
                self.step_equip_thumb_btn.setText("")
                self.step_equip_thumb_btn.setEnabled(True)
                self.step_equip_thumb_btn.setToolTip(f"点击放大查看 {eq.code} {eq.name}")
            else:
                self.step_equip_thumb_btn.setIcon(QIcon())
                self.step_equip_thumb_btn.setText("无图")
                self.step_equip_thumb_btn.setEnabled(False)
                self.step_equip_thumb_btn.setToolTip("该设备暂无实景图")

            if self._process_only_mode:
                self.step_equip_info_lbl.setText(
                    f"工序 {st.step_no} 调用设备：{eq.code} — {eq.name} | {eq.workcenter}"
                )
            else:
                override_note = (
                    f"（单步覆写 ¥{st.custom_rate_rmb_h:.1f}/h）"
                    if st.custom_rate_rmb_h is not None
                    else ""
                )
                self.step_equip_info_lbl.setText(
                    f"工序 {st.step_no} 调用设备：{eq.code} — {eq.name} | {eq.workcenter} | "
                    f"统一机时 ¥{eq.hourly_rate:.1f}/h{override_note}"
                )
        else:
            eff_rate = st.effective_rate(self._rates)
            self.step_equip_thumb_btn.setIcon(QIcon())
            self.step_equip_thumb_btn.setText("默认")
            self.step_equip_thumb_btn.setEnabled(False)
            self.step_equip_thumb_btn.setToolTip("按工种默认，未绑定具体设备")
            if self._process_only_mode:
                self.step_equip_info_lbl.setText(
                    f"工序 {st.step_no} 按工种默认：{st.workcenter}（{st.equipment or '工种默认设备'}）"
                )
            else:
                self.step_equip_info_lbl.setText(
                    f"工序 {st.step_no} 按工种默认：{st.workcenter}（{st.equipment or '工种默认设备'} | ¥{eff_rate:.1f}/h）"
                )

    def _on_zoom_step_equip_clicked(self) -> None:
        if self._current_step_equip_path is None or not self._current_step_equip_path.is_file():
            return
        dlg = EquipmentImageZoomDialog(
            self._current_step_equip_title,
            self._current_step_equip_path,
            parent=self,
            palette=self._palette,
        )
        dlg.exec()

    def build_operation_preset_menu(self) -> QMenu:
        """Build a compact QMenu listing all saved OperationPreset entries for one-click step insertion."""
        menu = QMenu(self)
        for op in self._rates.operation_presets:
            if op.step_type == "inhouse":
                eq = self._rates.get_equipment(op.equipment_code) if op.equipment_code else None
                eq_lbl = eq.name if eq is not None else op.workcenter
                label = (
                    f"[{op.code}] {op.name} — {eq_lbl} "
                    f"(准备{op.default_setup_min:.0f}分/单件{op.default_run_min:.0f}分)"
                )
            else:
                label = f"[{op.code}] {op.name} — 外协定额"
            act = QAction(label, menu)
            act.setData(op.code)
            act.triggered.connect(lambda _checked=False, code=op.code: self.add_step_from_preset(code))
            menu.addAction(act)
        return menu

    def _on_add_from_preset_clicked(self) -> None:
        if self._part is None:
            return
        menu = self.build_operation_preset_menu()
        menu.exec(self.btn_add_from_preset.mapToGlobal(self.btn_add_from_preset.rect().bottomLeft()))

    def _on_reuse_history_clicked(self) -> None:
        if self._part is None:
            return
        self.reuse_history_requested.emit(self._part.drawing_no)

    def add_step_from_preset(self, preset_code: str) -> bool:
        """Append a ProcessStep instantiated from the named OperationPreset and trigger live recalculation."""
        steps = self._editable_steps()
        if steps is None:
            return False
        op = self._rates.get_operation_preset(preset_code)
        if op is None:
            return False
        next_no = (max((s.step_no for s in steps), default=0) // 10 + 1) * 10
        steps.append(op.to_process_step(next_no, self._rates))
        ov = self._ensure_override()
        ov.custom_steps = steps
        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)
        return True

    def _on_add_step(self) -> None:
        steps = self._editable_steps()
        if steps is None:
            return
        next_no = (max((s.step_no for s in steps), default=0) // 10 + 1) * 10
        default_eq = self._rates.get_equipment("EQ-VMC850") or self._rates.default_equipment_for_workcenter("铣削/CNC")
        if default_eq is not None:
            wc_name = default_eq.workcenter
            eq_code: Optional[str] = default_eq.code
            eq_name = default_eq.name
        else:
            wc_name = "铣削/CNC"
            eq_code = None
            eq_name = self._rates.get_workcenter("铣削/CNC").equipment_label
        steps.append(
            ProcessStep(
                step_no=next_no,
                name="新增工序",
                workcenter=wc_name,
                equipment_code=eq_code,
                equipment=eq_name,
                description="人工新增工序内容",
                step_type="inhouse",
                setup_hours=round(15.0 / 60.0, 4),
                run_hours_per_unit=round(20.0 / 60.0, 4),
            )
        )
        ov = self._ensure_override()
        ov.custom_steps = steps
        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)

    def _on_del_step(self) -> None:
        row = self.steps_table.currentRow()
        steps = self._editable_steps()
        if steps is None or not (0 <= row < len(steps)):
            return
        if len(steps) <= 1:
            QMessageBox.warning(self, "无法删除", "零件至少需要保留 1 道工序。")
            return
        deleted = steps.pop(row)
        ov = self._ensure_override()
        ov.custom_steps = steps
        if deleted.step_type == "subcontract_ht" and not any(
            s.step_type == "subcontract_ht" for s in steps
        ):
            ov.heat_treat_cost_override = 0.0
        elif deleted.step_type == "subcontract_sf" and not any(
            s.step_type == "subcontract_sf" for s in steps
        ):
            ov.surface_treat_cost_override = 0.0
        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)

    def _move_step(self, delta: int) -> None:
        row = self.steps_table.currentRow()
        steps = self._editable_steps()
        if steps is None:
            return
        target = row + delta
        if not (0 <= row < len(steps)) or not (0 <= target < len(steps)):
            return
        steps[row], steps[target] = steps[target], steps[row]
        for idx, st in enumerate(steps, start=1):
            st.step_no = idx * 10
        ov = self._ensure_override()
        ov.custom_steps = steps
        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"
        self._emit_override(ov)
        if 0 <= target < self.steps_table.rowCount():
            self.steps_table.selectRow(target)

    def _on_reset_steps_only(self) -> None:
        if self._part is None or self._override is None:
            return
        ov = self._ensure_override()
        ov.custom_steps = None
        if ov.is_empty_default():
            self.override_reset.emit(self._part.drawing_no)
        else:
            self._emit_override(ov)

    def confirm_and_next(self) -> None:
        if self._part is None:
            return
        dno = self._part.drawing_no
        pending = self.collect_pending_edit()
        ov = pending[1] if pending is not None else self._ensure_override()
        ov.reviewer_note = self.note_edit.text().strip()
        ov.review_status = "已复审"
        self._emit_override(ov)
        self.advance_next_unreviewed.emit(dno)

    def mark_flagged(self) -> None:
        if self._part is None:
            return
        pending = self.collect_pending_edit()
        ov = pending[1] if pending is not None else self._ensure_override()
        ov.reviewer_note = self.note_edit.text().strip()
        ov.review_status = "存疑待核"
        self._emit_override(ov)

    def reset_part_override(self) -> None:
        if self._part is None:
            return
        self.override_reset.emit(self._part.drawing_no)

    def _on_zoom_clicked(self) -> None:
        self.blueprint_viewer.open_zoom_dialog()
