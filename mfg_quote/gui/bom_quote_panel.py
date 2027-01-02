"""BOM component bundle quotation panel with tri-state inclusion checkboxes and cost waterfall."""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import Callable, Collection, Dict, List, Optional, Tuple

import shiboken6
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.image_viewer import BlueprintViewerWidget, is_safe_blueprint_file

from mfg_quote.gui.styles import (
    ThemePalette,
    _ensure_checkmark_svg_path,
    _ensure_ui_svg_path,
    get_theme_palette,
)
from mfg_quote.models import (
    CostingScheme,
    PartItem,
    ProcessStep,
    ProjectAnalysisResult,
    ShopRatesConfig,
)


_UNGROUPED_MODULE = "未分组零件"
_INDETERMINATE_WHITE_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
    "<path d='M3.5 8h9' fill='none' stroke='#ffffff' "
    "stroke-width='2.2' stroke-linecap='round'/>"
    "</svg>"
)


def _module_key(part: PartItem) -> str:
    return (part.module or _UNGROUPED_MODULE).strip() or _UNGROUPED_MODULE


def _group_parts_by_module(parts: List[PartItem]) -> "OrderedDict[str, List[PartItem]]":
    buckets: Dict[str, List[PartItem]] = {}
    for part in parts:
        mod = _module_key(part)
        buckets.setdefault(mod, []).append(part)
    ordered: "OrderedDict[str, List[PartItem]]" = OrderedDict()
    for mod in sorted(buckets.keys()):
        ordered[mod] = buckets[mod]
    return ordered


class _NumericItem(QTableWidgetItem):
    """Right-aligned table item sorting numerically."""

    def __init__(self, text: str, sort_value: float) -> None:
        super().__init__(text)
        self._sort_value = sort_value
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _NumericItem):
            return self._sort_value < other._sort_value
        return super().__lt__(other)


class BomComponentQuotePanel(QWidget):
    """Unified BOM component bundling, inclusion toggling, part breakdown, and commercial waterfall."""

    component_inclusion_toggled = Signal(str, bool)  # (module_name, include_all)
    include_all_components_requested = Signal()
    part_inclusion_toggled = Signal(str, bool)  # (drawing_no, included)
    jump_to_part_requested = Signal(str)  # (drawing_no)
    cost_scheme_selected = Signal(str)  # (scheme_id)
    new_scheme_from_components_requested = Signal(list)  # (included_module_names)
    open_scheme_compare_requested = Signal()
    export_customer_quote_requested = Signal()
    quick_quote_rates_changed = Signal(dict)
    aux_visibility_changed = Signal(bool)

    def __init__(
        self,
        *,
        cost_charts: Optional[QWidget] = None,
        audit_summary_lbl: Optional[QLabel] = None,
        audit_table: Optional[QTableWidget] = None,
        blueprint_resolver: Optional[Callable[[PartItem], Optional[Path]]] = None,
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._result: Optional[ProjectAnalysisResult] = None
        self._grouped_parts: "OrderedDict[str, List[PartItem]]" = OrderedDict()
        self._module_check_states: Dict[str, Qt.CheckState] = {}
        self._selected_module: Optional[str] = None
        self._selected_part_dno: Optional[str] = None
        self._preview_part_dno: Optional[str] = None
        self._aux_preview_image_dirty: bool = False
        self._updating_tables: bool = False
        self._syncing_quick_rates: bool = False
        self._syncing_aux_scheme: bool = False

        self._cost_charts = cost_charts
        self._audit_summary_lbl = audit_summary_lbl
        self._audit_table = audit_table
        self._blueprint_resolver = blueprint_resolver

        self._build_ui()
        self.apply_theme(self._palette)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _make_kpi_card(
        self, title: str, value_obj_name: str = "kpiValue"
    ) -> Tuple[QFrame, QLabel, QLabel, QLabel]:
        frame = QFrame()
        frame.setObjectName("kpiCard")
        frame.setMinimumWidth(0)
        frame.setMaximumHeight(52)
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(0)
        t_lbl = QLabel(title)
        t_lbl.setObjectName("kpiTitle")
        v_lbl = QLabel("--")
        v_lbl.setObjectName(value_obj_name)
        s_lbl = QLabel("待载入数据")
        s_lbl.setObjectName("kpiSub")
        for lbl in (t_lbl, v_lbl, s_lbl):
            lbl.setMinimumWidth(0)
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            lay.addWidget(lbl)
        return frame, t_lbl, v_lbl, s_lbl

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # 1. Top 4 Clean Engineering KPI Cards (no fake lead-time or bottleneck days)
        kpi_row = QHBoxLayout()
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(6)
        c1, self.kpi_quote_title, self.kpi_quote_val, self.kpi_quote_sub = self._make_kpi_card(
            "最终含税总报价", "kpiValueAccent"
        )
        c2, self.kpi_bom_title, self.kpi_bom_val, self.kpi_bom_sub = self._make_kpi_card(
            "BOM 自制组件小计", "kpiValue"
        )
        c3, self.kpi_pur_title, self.kpi_pur_val, self.kpi_pur_sub = self._make_kpi_card(
            "外购与标准件", "kpiValue"
        )
        c4, self.kpi_hours_title, self.kpi_hours_val, self.kpi_hours_sub = self._make_kpi_card(
            "制造与装配工时", "kpiValueSuccess"
        )
        for card in (c1, c2, c3, c4):
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        # 2. Slim Anti-Rainbow Action Bar (32px, strictly 1 primaryBtn)
        action_bar = QFrame()
        action_bar.setObjectName("compactSummaryBar")
        action_bar.setFixedHeight(32)
        self.action_bar = action_bar
        bar_lay = QHBoxLayout(action_bar)
        bar_lay.setContentsMargins(6, 2, 6, 2)
        bar_lay.setSpacing(6)

        self.btn_include_all_components = QPushButton("全部组件计入")
        self.btn_include_all_components.setProperty("compact", "true")
        self.btn_include_all_components.setFixedHeight(26)
        self.btn_include_all_components.clicked.connect(
            self.include_all_components_requested.emit
        )
        bar_lay.addWidget(self.btn_include_all_components)

        self.btn_new_scheme_from_bom = QPushButton("按当前组件新建方案...")
        self.btn_new_scheme_from_bom.setProperty("compact", "true")
        self.btn_new_scheme_from_bom.setFixedHeight(26)
        self.btn_new_scheme_from_bom.clicked.connect(
            lambda: self.new_scheme_from_components_requested.emit(
                self.included_module_names()
            )
        )
        bar_lay.addWidget(self.btn_new_scheme_from_bom)

        self.btn_compare_schemes = QPushButton("方案对比...")
        self.btn_compare_schemes.setProperty("compact", "true")
        self.btn_compare_schemes.setFixedHeight(26)
        self.btn_compare_schemes.clicked.connect(self.open_scheme_compare_requested.emit)
        bar_lay.addWidget(self.btn_compare_schemes)

        self.lbl_action_hint = QLabel("勾选组件整组计入或移出当前方案报价")
        self.lbl_action_hint.setObjectName("mutedLabel")
        self.lbl_action_hint.setMinimumWidth(0)
        self.lbl_action_hint.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.lbl_action_hint.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.lbl_action_hint.setToolTip(self.lbl_action_hint.text())
        bar_lay.addWidget(self.lbl_action_hint, 1)

        self.btn_export_bom_quote = QPushButton("导出组件报价单")
        self.btn_export_bom_quote.setObjectName("primaryBtn")
        self.btn_export_bom_quote.setProperty("compact", "true")
        self.btn_export_bom_quote.setFixedHeight(26)
        self.btn_export_bom_quote.clicked.connect(self.export_customer_quote_requested.emit)
        bar_lay.addWidget(self.btn_export_bom_quote)

        root.addWidget(action_bar)

        # 3. Main Horizontal Split: Left Quote Workspace + Right Auxiliary Panel
        self.h_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.h_splitter.setChildrenCollapsible(True)

        # Left Pane: Vertical Splitter (BOM Bundles + Detail Tabs)
        self.main_splitter = QSplitter(Qt.Orientation.Vertical)

        # Top: BOM Component Bundle Table (8 columns, hairline)
        self.bom_bundle_table = QTableWidget(0, 8)
        self.bom_bundle_table.setHorizontalHeaderLabels([
            "计入",
            "BOM 组件名称",
            "计入/总种数",
            "工时(h)",
            "材料成本(元)",
            "加工/外协(元)",
            "组件小计(元)",
            "占比",
        ])
        self.bom_bundle_table.setMinimumHeight(140)
        self.bom_bundle_table.setShowGrid(False)
        self.bom_bundle_table.setAlternatingRowColors(True)
        self.bom_bundle_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.bom_bundle_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.bom_bundle_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.bom_bundle_table.verticalHeader().setVisible(False)
        self.bom_bundle_table.verticalHeader().setDefaultSectionSize(30)
        self.bom_bundle_table.itemChanged.connect(self._on_bundle_item_changed)
        self.bom_bundle_table.itemSelectionChanged.connect(self._on_bundle_selection_changed)

        b_hdr = self.bom_bundle_table.horizontalHeader()
        b_hdr.setStretchLastSection(False)
        b_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        b_hdr.resizeSection(0, 44)
        b_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col, width in (
            (2, 84),
            (3, 76),
            (4, 98),
            (5, 108),
            (6, 108),
            (7, 66),
        ):
            b_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            b_hdr.resizeSection(col, width)
        self.main_splitter.addWidget(self.bom_bundle_table)

        # Bottom: Detail Sub-Tabs (2 clean tabs: parts breakdown + cost charts & audit)
        self.detail_tabs = QTabWidget()
        self.detail_tabs.tabBar().setUsesScrollButtons(False)
        self.detail_tabs.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.detail_tabs.tabBar().setExpanding(False)

        # Sub-tab 0: Selected Component Parts (8 columns, hairline)
        self.bom_parts_table = QTableWidget(0, 8)
        self.bom_parts_table.setHorizontalHeaderLabels([
            "计入",
            "图号",
            "零件名称",
            "材料",
            "件数",
            "工序路线",
            "工时(h)",
            "小计(元)",
        ])
        self.bom_parts_table.setShowGrid(False)
        self.bom_parts_table.setAlternatingRowColors(True)
        self.bom_parts_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.bom_parts_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.bom_parts_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.bom_parts_table.verticalHeader().setVisible(False)
        self.bom_parts_table.verticalHeader().setDefaultSectionSize(28)
        self.bom_parts_table.itemChanged.connect(self._on_part_item_changed)
        self.bom_parts_table.itemSelectionChanged.connect(self._on_part_selection_changed)
        self.bom_parts_table.cellDoubleClicked.connect(self._on_part_double_clicked)

        p_hdr = self.bom_parts_table.horizontalHeader()
        p_hdr.setStretchLastSection(False)
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        p_hdr.resizeSection(0, 44)
        p_hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for col, width in (
            (1, 112),
            (2, 148),
            (3, 84),
            (4, 56),
            (6, 74),
            (7, 98),
        ):
            p_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            p_hdr.resizeSection(col, width)
        self.detail_tabs.addTab(self.bom_parts_table, "组件内零件明细")

        # Sub-tab 1: Cost Structure & Original Audit
        audit_tab = QWidget()
        audit_lay = QVBoxLayout(audit_tab)
        audit_lay.setContentsMargins(6, 6, 6, 6)
        audit_lay.setSpacing(6)
        audit_split = QSplitter(Qt.Orientation.Vertical)
        audit_split.setChildrenCollapsible(True)
        if self._cost_charts is not None:
            self._cost_charts.setMinimumHeight(180)
            audit_split.addWidget(self._cost_charts)
        audit_bottom = QWidget()
        ab_lay = QVBoxLayout(audit_bottom)
        ab_lay.setContentsMargins(0, 0, 0, 0)
        ab_lay.setSpacing(4)
        if self._audit_summary_lbl is not None:
            ab_lay.addWidget(self._audit_summary_lbl)
        if self._audit_table is not None:
            self._audit_table.setShowGrid(False)
            ab_lay.addWidget(self._audit_table, 1)
        if self._audit_summary_lbl is not None or self._audit_table is not None:
            audit_split.addWidget(audit_bottom)
        if audit_split.count() >= 2:
            audit_split.setStretchFactor(0, 7)
            audit_split.setStretchFactor(1, 3)
            audit_split.setSizes([280, 120])
        audit_lay.addWidget(audit_split, 1)
        self.detail_tabs.addTab(audit_tab, "成本图表与校验")

        self.main_splitter.addWidget(self.detail_tabs)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setStretchFactor(0, 6)
        self.main_splitter.setStretchFactor(1, 4)
        self.main_splitter.setSizes([380, 220])
        self.h_splitter.addWidget(self.main_splitter)

        # Right Pane: Auxiliary Panel (Pinned Scheme Card + Commercial Waterfall + Process Details & Blueprint)
        self.aux_panel = QFrame()
        self.aux_panel.setObjectName("quoteAuxPanel")
        self.aux_panel.setMinimumWidth(300)
        aux_lay = QVBoxLayout(self.aux_panel)
        aux_lay.setContentsMargins(4, 4, 4, 4)
        aux_lay.setSpacing(4)

        self.aux_scheme_card = QFrame()
        self.aux_scheme_card.setObjectName("quoteAuxSchemeCard")
        sc_lay = QVBoxLayout(self.aux_scheme_card)
        sc_lay.setContentsMargins(6, 5, 6, 5)
        sc_lay.setSpacing(4)

        sc_row1 = QHBoxLayout()
        sc_row1.setContentsMargins(0, 0, 0, 0)
        sc_row1.setSpacing(6)
        lbl_aux_scheme = QLabel("报价方案")
        lbl_aux_scheme.setObjectName("mutedLabel")
        sc_row1.addWidget(lbl_aux_scheme)

        self.cb_aux_cost_scheme = QComboBox()
        self.cb_aux_cost_scheme.setFixedHeight(28)
        self.cb_aux_cost_scheme.setMinimumWidth(0)
        self.cb_aux_cost_scheme.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.cb_aux_cost_scheme.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cb_aux_cost_scheme.setToolTip(
            "切换当前项目报价方案（按不同 BOM 组件/零件计入范围实时重算）"
        )
        self.cb_aux_cost_scheme.addItem("默认全套方案 (0/0)", "default")
        self.cb_aux_cost_scheme.currentIndexChanged.connect(
            self._on_aux_cost_scheme_combo_changed
        )
        sc_row1.addWidget(self.cb_aux_cost_scheme, 1)

        self.btn_aux_scheme_menu = QToolButton()
        self.btn_aux_scheme_menu.setText("管理")
        self.btn_aux_scheme_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_aux_scheme_menu.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.btn_aux_scheme_menu.setIconSize(QSize(14, 14))
        self.btn_aux_scheme_menu.setFixedHeight(28)
        self.btn_aux_scheme_menu.setToolTip("新建、复制、重命名、删除或对比报价方案")
        sc_row1.addWidget(self.btn_aux_scheme_menu)
        sc_lay.addLayout(sc_row1)

        sc_row2 = QHBoxLayout()
        sc_row2.setContentsMargins(0, 0, 0, 0)
        sc_row2.setSpacing(6)
        self.lbl_aux_scheme_meta = QLabel("计入 0/0 种零件")
        self.lbl_aux_scheme_meta.setObjectName("mutedLabel")
        self.lbl_aux_scheme_meta.setMinimumWidth(0)
        self.lbl_aux_scheme_meta.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        sc_row2.addWidget(self.lbl_aux_scheme_meta, 1)

        self.btn_aux_include_all = QPushButton("全部计入")
        self.btn_aux_include_all.setProperty("compact", "true")
        self.btn_aux_include_all.setFixedHeight(24)
        self.btn_aux_include_all.setToolTip("将当前项目全部 BOM 组件与零件重新计入当前方案报价")
        self.btn_aux_include_all.clicked.connect(
            self.include_all_components_requested.emit
        )
        sc_row2.addWidget(self.btn_aux_include_all)

        self.btn_aux_compare_schemes = QPushButton("对比")
        self.btn_aux_compare_schemes.setProperty("compact", "true")
        self.btn_aux_compare_schemes.setFixedHeight(24)
        self.btn_aux_compare_schemes.setToolTip("并排对比与管理不同 BOM 组件/零件报价方案")
        self.btn_aux_compare_schemes.clicked.connect(
            self.open_scheme_compare_requested.emit
        )
        sc_row2.addWidget(self.btn_aux_compare_schemes)
        sc_lay.addLayout(sc_row2)

        aux_lay.addWidget(self.aux_scheme_card, 0)

        self.aux_tabs = QTabWidget()
        self.aux_tabs.tabBar().setUsesScrollButtons(False)
        self.aux_tabs.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.aux_tabs.tabBar().setExpanding(False)

        # Aux Tab 0: Commercial Waterfall + Quick Rate Controls
        aux_summary_tab = QWidget()
        as_lay = QVBoxLayout(aux_summary_tab)
        as_lay.setContentsMargins(4, 4, 4, 4)
        as_lay.setSpacing(4)

        self.waterfall_table = QTableWidget(0, 3)
        self.waterfall_table.setHorizontalHeaderLabels([
            "报价项目",
            "金额 (RMB)",
            "占比",
        ])
        self.waterfall_table.setShowGrid(False)
        self.waterfall_table.setAlternatingRowColors(True)
        self.waterfall_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.waterfall_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.waterfall_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.waterfall_table.verticalHeader().setVisible(False)
        self.waterfall_table.verticalHeader().setDefaultSectionSize(24)

        w_hdr = self.waterfall_table.horizontalHeader()
        w_hdr.setStretchLastSection(False)
        w_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        w_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        w_hdr.resizeSection(1, 104)
        w_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        w_hdr.resizeSection(2, 62)
        as_lay.addWidget(self.waterfall_table, 1)

        self.quick_rates_box = QGroupBox("快捷报价调参")
        qr_grid = QGridLayout(self.quick_rates_box)
        qr_grid.setContentsMargins(8, 4, 8, 5)
        qr_grid.setHorizontalSpacing(8)
        qr_grid.setVerticalSpacing(4)

        self.sp_quick_batch = QSpinBox()
        self.sp_quick_batch.setRange(1, 9999)
        self.sp_quick_batch.setSuffix(" 台/套")
        self.sp_quick_batch.setKeyboardTracking(False)

        self.sp_quick_assembly_h = QDoubleSpinBox()
        self.sp_quick_assembly_h.setRange(0.0, 5000.0)
        self.sp_quick_assembly_h.setDecimals(1)
        self.sp_quick_assembly_h.setSingleStep(1.0)
        self.sp_quick_assembly_h.setSuffix(" h")
        self.sp_quick_assembly_h.setKeyboardTracking(False)

        self.sp_quick_overhead = QDoubleSpinBox()
        self.sp_quick_overhead.setRange(0.0, 100.0)
        self.sp_quick_overhead.setDecimals(1)
        self.sp_quick_overhead.setSingleStep(0.5)
        self.sp_quick_overhead.setSuffix("%")
        self.sp_quick_overhead.setKeyboardTracking(False)

        self.sp_quick_profit = QDoubleSpinBox()
        self.sp_quick_profit.setRange(0.0, 100.0)
        self.sp_quick_profit.setDecimals(1)
        self.sp_quick_profit.setSingleStep(0.5)
        self.sp_quick_profit.setSuffix("%")
        self.sp_quick_profit.setKeyboardTracking(False)

        self.sp_quick_vat = QDoubleSpinBox()
        self.sp_quick_vat.setRange(0.0, 50.0)
        self.sp_quick_vat.setDecimals(1)
        self.sp_quick_vat.setSingleStep(1.0)
        self.sp_quick_vat.setSuffix("%")
        self.sp_quick_vat.setKeyboardTracking(False)

        self.chk_quick_include_vat = QCheckBox("含税报价")
        self.chk_quick_include_vat.setChecked(True)

        qr_grid.addWidget(QLabel("生产批量"), 0, 0)
        qr_grid.addWidget(self.sp_quick_batch, 0, 1)
        qr_grid.addWidget(QLabel("整机装配"), 1, 0)
        qr_grid.addWidget(self.sp_quick_assembly_h, 1, 1)
        qr_grid.addWidget(QLabel("管理费率"), 2, 0)
        qr_grid.addWidget(self.sp_quick_overhead, 2, 1)
        qr_grid.addWidget(QLabel("利润率"), 3, 0)
        qr_grid.addWidget(self.sp_quick_profit, 3, 1)
        qr_grid.addWidget(QLabel("增值税率"), 4, 0)
        qr_grid.addWidget(self.sp_quick_vat, 4, 1)
        qr_grid.addWidget(self.chk_quick_include_vat, 5, 0, 1, 2)
        qr_grid.setColumnStretch(1, 1)

        for sp in (
            self.sp_quick_batch,
            self.sp_quick_assembly_h,
            self.sp_quick_overhead,
            self.sp_quick_profit,
            self.sp_quick_vat,
        ):
            sp.valueChanged.connect(self._on_quick_rate_edited)
        self.chk_quick_include_vat.toggled.connect(self._on_quick_rate_edited)

        as_lay.addWidget(self.quick_rates_box, 0)
        self.aux_tabs.addTab(aux_summary_tab, "商务汇总与调参")

        # Aux Tab 1: Selected Part Process Details & Blueprint Viewer
        aux_preview_tab = QWidget()
        ap_lay = QVBoxLayout(aux_preview_tab)
        ap_lay.setContentsMargins(6, 6, 6, 6)
        ap_lay.setSpacing(6)

        self.lbl_aux_part_title = QLabel("请选择左侧零件")
        title_font = QFont(self.lbl_aux_part_title.font())
        title_font.setBold(True)
        self.lbl_aux_part_title.setFont(title_font)
        self.lbl_aux_part_title.setWordWrap(True)
        ap_lay.addWidget(self.lbl_aux_part_title)

        self.lbl_aux_part_meta = QLabel("点击左侧组件内零件即可查看材料、重量、蓝图与成本构成。")
        self.lbl_aux_part_meta.setObjectName("mutedLabel")
        self.lbl_aux_part_meta.setWordWrap(True)
        ap_lay.addWidget(self.lbl_aux_part_meta)

        self.aux_preview_splitter = QSplitter(Qt.Orientation.Vertical)

        self.aux_steps_table = QTableWidget(0, 5)
        self.aux_steps_table.setHorizontalHeaderLabels([
            "序",
            "工序名称",
            "工种 / 设备",
            "工时(h)",
            "费用(元)",
        ])
        self.aux_steps_table.setShowGrid(False)
        self.aux_steps_table.setAlternatingRowColors(True)
        self.aux_steps_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.aux_steps_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.aux_steps_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.aux_steps_table.verticalHeader().setVisible(False)
        self.aux_steps_table.verticalHeader().setDefaultSectionSize(25)
        self.aux_steps_table.setMinimumHeight(120)
        st_hdr = self.aux_steps_table.horizontalHeader()
        st_hdr.setStretchLastSection(False)
        st_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        st_hdr.resizeSection(0, 34)
        st_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col, width in ((2, 108), (3, 58), (4, 74)):
            st_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            st_hdr.resizeSection(col, width)
        self.aux_preview_splitter.addWidget(self.aux_steps_table)

        self.aux_blueprint_viewer = BlueprintViewerWidget(
            compact_toolbar=True,
            empty_hint="暂无蓝图预览",
            palette=self._palette,
        )
        self.aux_blueprint_viewer.setMinimumHeight(130)
        self.aux_preview_splitter.addWidget(self.aux_blueprint_viewer)

        self.aux_preview_splitter.setStretchFactor(0, 5)
        self.aux_preview_splitter.setStretchFactor(1, 5)
        self.aux_preview_splitter.setSizes([210, 210])
        ap_lay.addWidget(self.aux_preview_splitter, 1)

        self.lbl_aux_part_cost = QLabel("")
        self.lbl_aux_part_cost.setWordWrap(True)
        ap_lay.addWidget(self.lbl_aux_part_cost)

        self.btn_aux_edit_process = QPushButton("在工艺页编辑此零件")
        self.btn_aux_edit_process.setProperty("compact", "true")
        self.btn_aux_edit_process.setFixedHeight(28)
        self.btn_aux_edit_process.setEnabled(False)
        self.btn_aux_edit_process.clicked.connect(self._on_aux_edit_process_clicked)
        ap_lay.addWidget(self.btn_aux_edit_process)

        self.aux_tabs.addTab(aux_preview_tab, "工艺明细与蓝图")
        self.aux_tabs.currentChanged.connect(self._on_aux_tab_changed)

        aux_lay.addWidget(self.aux_tabs, 1)
        self.h_splitter.addWidget(self.aux_panel)

        self.h_splitter.setStretchFactor(0, 7)
        self.h_splitter.setStretchFactor(1, 3)
        self.h_splitter.setSizes([860, 420])
        root.addWidget(self.h_splitter, 1)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_compact_header_mode(self, compact: bool) -> None:
        self.action_bar.setVisible(not bool(compact))

    def set_scheme_menu(self, menu: QMenu) -> None:
        """Attach the shared costing scheme management menu onto the auxiliary panel button."""
        self.btn_aux_scheme_menu.setMenu(menu)

    def set_costing_schemes(
        self,
        schemes: List[CostingScheme],
        active_scheme_id: str,
        total_parts: int,
        valid_drawing_nos: Collection[str],
    ) -> None:
        """Synchronize the pinned auxiliary scheme selector without emitting selection signals."""
        valid_set = set(valid_drawing_nos)
        total = max(0, int(total_parts))
        self._syncing_aux_scheme = True
        try:
            self.cb_aux_cost_scheme.clear()
            if not schemes:
                self.cb_aux_cost_scheme.addItem(f"默认全套方案 (0/{total})", "default")
                self.lbl_aux_scheme_meta.setText(f"计入 0/{total} 种零件")
                self.lbl_aux_scheme_meta.setToolTip("")
                self.btn_aux_include_all.setText("全部计入")
                self.btn_aux_include_all.setEnabled(False)
                self.btn_aux_include_all.setToolTip("当前暂无可计入零件")
                return

            selected_idx = 0
            active_scheme = schemes[0]
            for idx, sch in enumerate(schemes):
                excl_in_proj = sum(1 for d in sch.excluded_drawing_nos if d in valid_set)
                inc_cnt = max(0, total - excl_in_proj)
                self.cb_aux_cost_scheme.addItem(
                    f"{sch.name} ({inc_cnt}/{total})", sch.scheme_id
                )
                if sch.scheme_id == active_scheme_id:
                    selected_idx = idx
                    active_scheme = sch
            self.cb_aux_cost_scheme.setCurrentIndex(selected_idx)

            excl_active = sum(1 for d in active_scheme.excluded_drawing_nos if d in valid_set)
            inc_active = max(0, total - excl_active)
            meta_txt = (
                f"计入 {inc_active}/{total} 种 · 排除 {excl_active} 种"
                if excl_active > 0
                else f"全套计入 {total}/{total} 种"
            )
            self.lbl_aux_scheme_meta.setText(meta_txt)
            self.lbl_aux_scheme_meta.setToolTip(
                f"当前报价方案：{active_scheme.name}\n{meta_txt}"
            )
            self.cb_aux_cost_scheme.setToolTip(
                f"当前报价方案：{active_scheme.name}\n{meta_txt}"
            )
            self.btn_aux_include_all.setText("全部计入")
            self.btn_aux_include_all.setEnabled(excl_active > 0)
            self.btn_aux_include_all.setToolTip(
                "将全部已排除零件重新计入当前方案报价"
                if excl_active > 0
                else "当前已全套计入报价"
            )
        finally:
            self._syncing_aux_scheme = False

    def _on_aux_cost_scheme_combo_changed(self, idx: int) -> None:
        if self._syncing_aux_scheme or idx < 0:
            return
        sid = str(self.cb_aux_cost_scheme.itemData(idx) or "").strip()
        if sid:
            self.cost_scheme_selected.emit(sid)

    def set_aux_panel_visible(self, visible: bool) -> None:
        """Show or hide the right-side auxiliary panel and rebalance horizontal splitter sizes."""
        flag = bool(visible)
        changed = (not self.aux_panel.isHidden()) != flag
        self.aux_panel.setVisible(flag)
        if flag:
            total_w = self.h_splitter.width()
            if total_w <= 0:
                total_w = sum(self.h_splitter.sizes())
            if total_w >= 1100:
                aux_w = 420
                self.h_splitter.setSizes([max(500, total_w - aux_w), aux_w])
            elif total_w >= 620:
                aux_w = max(300, min(420, int(round(total_w * 0.33))))
                self.h_splitter.setSizes([max(280, total_w - aux_w), aux_w])
            else:
                self.h_splitter.setSizes([860, 420])
        if changed:
            self.aux_visibility_changed.emit(flag)
        if flag and self._aux_preview_image_dirty and self.aux_tabs.currentIndex() == 1:
            self._update_aux_part_preview()

    def is_aux_panel_visible(self) -> bool:
        """Return True when the right-side auxiliary panel is not hidden."""
        return not self.aux_panel.isHidden()

    def included_module_names(self) -> List[str]:
        """Return sorted module names that currently have at least one included part."""
        names: List[str] = []
        for mod, parts in self._grouped_parts.items():
            if any(p.included_in_cost for p in parts):
                names.append(mod)
        return names

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        table_qss = (
            f"QTableWidget {{ gridline-color: transparent; border: 1px solid {palette.border}; }}"
            f"QTableWidget::item {{ border-bottom: 1px solid {palette.divider}; padding: 3px 6px; }}"
        )
        check_svg = _ensure_checkmark_svg_path()
        indet_svg = _ensure_ui_svg_path("indeterminate_white.svg", _INDETERMINATE_WHITE_SVG)
        check_img = f'image: url("{check_svg}");' if check_svg else "image: none;"
        indet_img = f'image: url("{indet_svg}");' if indet_svg else "image: none;"
        if palette.is_light:
            chk_bg = "#ffffff"
            chk_border = "#64748b"
            chk_hover_border = palette.primary
            chk_checked_bg = palette.primary
            chk_checked_border = palette.primary_hover
            chk_checked_hover_bg = palette.primary_hover
        else:
            chk_bg = palette.btn_bg
            chk_border = "#64748b"
            chk_hover_border = "#94a3b8"
            chk_checked_bg = "#3b82f6"
            chk_checked_border = "#60a5fa"
            chk_checked_hover_bg = "#2563eb"
        bundle_qss = (
            table_qss
            + f"QTableWidget::indicator {{"
            f"  width: 15px; height: 15px; border: 1px solid {chk_border};"
            f"  border-radius: 3px; background-color: {chk_bg}; }}"
            f"QTableWidget::indicator:hover {{ border-color: {chk_hover_border}; }}"
            f"QTableWidget::indicator:unchecked {{"
            f"  background-color: {chk_bg}; border-color: {chk_border}; image: none; }}"
            f"QTableWidget::indicator:checked {{"
            f"  background-color: {chk_checked_bg}; border-color: {chk_checked_border}; {check_img} }}"
            f"QTableWidget::indicator:checked:hover {{"
            f"  background-color: {chk_checked_hover_bg}; border-color: {chk_checked_border}; {check_img} }}"
            f"QTableWidget::indicator:indeterminate {{"
            f"  background-color: {chk_checked_bg}; border-color: {chk_checked_border}; {indet_img} }}"
            f"QTableWidget::indicator:indeterminate:hover {{"
            f"  background-color: {chk_checked_hover_bg}; border-color: {chk_checked_border}; {indet_img} }}"
            f"QTableWidget::indicator:disabled {{"
            f"  background-color: {palette.btn_disabled_bg}; border-color: {palette.btn_disabled_border}; }}"
            f"QTableWidget::indicator:checked:disabled {{"
            f"  background-color: {palette.border_strong}; border-color: {palette.btn_disabled_border}; {check_img} }}"
            f"QTableWidget::indicator:indeterminate:disabled {{"
            f"  background-color: {palette.border_strong}; border-color: {palette.btn_disabled_border}; {indet_img} }}"
        )
        self.bom_bundle_table.setStyleSheet(bundle_qss)
        self.bom_parts_table.setStyleSheet(table_qss)
        self.waterfall_table.setStyleSheet(table_qss)
        self.aux_steps_table.setStyleSheet(table_qss)
        self.aux_panel.setStyleSheet(
            f"QFrame#quoteAuxPanel {{"
            f"  background-color: {palette.surface_bg};"
            f"  border: 1px solid {palette.border};"
            f"  border-radius: 6px;"
            f"}}"
        )
        self.aux_scheme_card.setStyleSheet(
            f"QFrame#quoteAuxSchemeCard {{"
            f"  background-color: {palette.surface_alt_bg};"
            f"  border: 1px solid {palette.border};"
            f"  border-radius: 5px;"
            f"}}"
        )
        self.btn_aux_scheme_menu.setIcon(
            make_icon(
                "layers",
                palette.text_secondary,
                disabled_color=palette.text_disabled,
                size=14,
            )
        )
        self.aux_blueprint_viewer.apply_theme(palette)
        if self._audit_table is not None:
            self._audit_table.setStyleSheet(table_qss)
        if self._result is not None:
            self._render_all(self._result)

    def set_result(self, res: ProjectAnalysisResult) -> None:
        self._result = res
        self._grouped_parts = _group_parts_by_module(res.parts)
        if self._selected_module not in self._grouped_parts:
            self._selected_module = next(iter(self._grouped_parts.keys()), None)
        self._render_all(res)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def _render_all(self, res: ProjectAnalysisResult) -> None:
        self._render_kpis(res)
        self._render_bundle_table(res)
        self._render_selected_module_parts(res)
        self._render_waterfall_table(res)
        self._sync_quick_rates_from_result(res)

    def _sync_quick_rates_from_result(self, res: ProjectAnalysisResult) -> None:
        rates = res.rates
        self._syncing_quick_rates = True
        try:
            self.sp_quick_batch.setValue(max(1, min(9999, int(rates.batch_sets))))
            self.sp_quick_assembly_h.setValue(
                max(0.0, min(5000.0, float(rates.final_assembly_hours_per_set)))
            )
            self.sp_quick_overhead.setValue(max(0.0, min(100.0, float(rates.overhead_pct))))
            self.sp_quick_profit.setValue(max(0.0, min(100.0, float(rates.profit_pct))))
            self.sp_quick_vat.setValue(max(0.0, min(50.0, float(rates.vat_pct))))
            self.chk_quick_include_vat.setChecked(bool(rates.include_vat))
        finally:
            self._syncing_quick_rates = False

    def _render_kpis(self, res: ProjectAnalysisResult) -> None:
        vat_tag = "含税" if res.rates.include_vat else "未税"
        self.kpi_quote_title.setText(f"最终{vat_tag}总报价")
        self.kpi_quote_val.setText(f"¥{res.grand_total_quote:,.2f}")
        q_sub = f"单台 ¥{res.unit_machine_quote:,.0f} · 直接成本 ¥{res.direct_cost_subtotal:,.0f}"
        self.kpi_quote_sub.setText(q_sub)
        self.kpi_quote_sub.setToolTip(
            f"方案: {res.active_scheme_name}\n"
            f"单台折合报价: ¥{res.unit_machine_quote:,.2f}\n"
            f"直接成本小计: ¥{res.direct_cost_subtotal:,.2f}"
        )

        tot_mod = len(self._grouped_parts)
        inc_mod = sum(
            1 for parts in self._grouped_parts.values() if any(p.included_in_cost for p in parts)
        )
        self.kpi_bom_val.setText(f"¥{res.self_made_cost:,.2f}")
        b_sub = f"计入 {inc_mod}/{tot_mod} 组件 · {res.included_part_types}/{res.total_part_types} 种零件"
        self.kpi_bom_sub.setText(b_sub)
        self.kpi_bom_sub.setToolTip(b_sub)

        self.kpi_pur_val.setText(f"¥{res.purchased_cost:,.2f}")
        p_sub = f"{len(res.purchased_items)} 项外购件 · 装配 ¥{res.final_assembly_cost:,.0f}"
        self.kpi_pur_sub.setText(p_sub)
        self.kpi_pur_sub.setToolTip(p_sub)

        self.kpi_hours_val.setText(f"{res.total_hours:,.1f} h")
        if res.total_part_types == 0 and not res.purchased_items:
            h_sub = "暂无待加工零件"
        else:
            self_h = sum(p.total_process_hours for p in res.parts if p.included_in_cost)
            h_sub = f"自制加工 {self_h:.1f} h · 整机装配 {res.final_assembly_hours:.1f} h"
        self.kpi_hours_sub.setText(h_sub)
        self.kpi_hours_sub.setToolTip(h_sub)

    def _module_totals(
        self, parts: List[PartItem], batch_sets: int, *, included_only: bool
    ) -> Tuple[int, int, float, float, float, float, float, float, float]:
        chosen = [p for p in parts if p.included_in_cost] if included_only else parts
        cnt = len(chosen)
        pcs = sum(p.qty * batch_sets for p in chosen)
        net_wt = sum(p.effective_weight_kg * p.qty * batch_sets for p in chosen)
        hrs = sum(p.total_process_hours for p in chosen)
        mat_cost = sum(p.material_cost for p in chosen)
        mach_weld = sum(p.machining_cost + p.welding_cost for p in chosen)
        ht_sf = sum(p.heat_treat_cost + p.surface_treat_cost for p in chosen)
        extra = sum(p.extra_cost_rmb for p in chosen)
        subtotal = sum(p.batch_cost for p in chosen)
        return cnt, pcs, net_wt, hrs, mat_cost, mach_weld, ht_sf, extra, subtotal

    def _render_bundle_table(self, res: ProjectAnalysisResult) -> None:
        pal = self._palette
        batch_sets = max(1, res.rates.batch_sets)
        self_total = res.self_made_cost
        modules = list(self._grouped_parts.items())

        self._updating_tables = True
        try:
            self._module_check_states.clear()
            self.bom_bundle_table.setRowCount(len(modules))
            select_row = -1

            for r, (mod_name, parts) in enumerate(modules):
                tot_cnt = len(parts)
                inc_cnt = sum(1 for p in parts if p.included_in_cost)
                if inc_cnt == tot_cnt and tot_cnt > 0:
                    chk_state = Qt.CheckState.Checked
                elif inc_cnt == 0:
                    chk_state = Qt.CheckState.Unchecked
                else:
                    chk_state = Qt.CheckState.PartiallyChecked
                self._module_check_states[mod_name] = chk_state

                chk_item = QTableWidgetItem()
                chk_item.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                chk_item.setCheckState(chk_state)
                chk_item.setData(Qt.ItemDataRole.UserRole, mod_name)
                chk_item.setToolTip(
                    "已全部计入（点击移出该组件）"
                    if chk_state == Qt.CheckState.Checked
                    else (
                        "部分零件计入（点击全部计入该组件）"
                        if chk_state == Qt.CheckState.PartiallyChecked
                        else "已全部移出（点击全部计入该组件）"
                    )
                )
                self.bom_bundle_table.setItem(r, 0, chk_item)

                mod_item = QTableWidgetItem(mod_name)
                mod_item.setData(Qt.ItemDataRole.UserRole, mod_name)
                self.bom_bundle_table.setItem(r, 1, mod_item)

                cnt_item = QTableWidgetItem(f"{inc_cnt} / {tot_cnt}")
                cnt_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.bom_bundle_table.setItem(r, 2, cnt_item)

                _cnt, pcs, net_wt, hrs, mat_c, mw_c, htsf_c, extra_c, sub_c = self._module_totals(
                    parts, batch_sets, included_only=True
                )
                share_pct = (sub_c / self_total * 100.0) if self_total > 0.0 else 0.0
                proc_out_c = mw_c + htsf_c + extra_c

                cnt_item.setToolTip(f"计入 {pcs} 件 · 总净重 {net_wt:.2f} kg")
                self.bom_bundle_table.setItem(r, 3, _NumericItem(f"{hrs:.1f}", hrs))
                self.bom_bundle_table.setItem(r, 4, _NumericItem(f"{mat_c:,.2f}", mat_c))

                proc_item = _NumericItem(f"{proc_out_c:,.2f}", proc_out_c)
                proc_item.setToolTip(
                    f"加工/铆焊 ¥{mw_c:,.2f} | 热/表处理 ¥{htsf_c:,.2f} | 其他 ¥{extra_c:,.2f}"
                )
                self.bom_bundle_table.setItem(r, 5, proc_item)

                sub_item = _NumericItem(f"{sub_c:,.2f}", sub_c)
                if inc_cnt > 0:
                    sub_font = QFont(sub_item.font())
                    sub_font.setBold(True)
                    sub_item.setFont(sub_font)
                self.bom_bundle_table.setItem(r, 6, sub_item)
                self.bom_bundle_table.setItem(r, 7, _NumericItem(f"{share_pct:.1f}%", share_pct))

                if inc_cnt < tot_cnt:
                    _fc, _fp, _fw, _fh, fm, fmw, fhtsf, fext, fsub = self._module_totals(
                        parts, batch_sets, included_only=False
                    )
                    ref_tip = (
                        f"组件全量参考: 材料 ¥{fm:,.2f} | 加工/焊 ¥{fmw:,.2f} | "
                        f"热/表 ¥{fhtsf:,.2f} | 其他 ¥{fext:,.2f} | 合计 ¥{fsub:,.2f}"
                    )
                    sub_item.setToolTip(ref_tip)
                    mod_item.setToolTip(ref_tip)
                elif extra_c > 0.0:
                    sub_item.setToolTip(f"含其他/工装附加费: ¥{extra_c:,.2f}")

                if inc_cnt == 0:
                    for c in range(1, 8):
                        cell = self.bom_bundle_table.item(r, c)
                        if cell is None:
                            continue
                        font = QFont(cell.font())
                        font.setStrikeOut(4 <= c <= 6)
                        cell.setFont(font)
                        cell.setForeground(QColor(pal.text_disabled))
                elif inc_cnt < tot_cnt:
                    cnt_item.setForeground(QColor(pal.kpi_warn_fg))

                if mod_name == self._selected_module:
                    select_row = r

            if select_row < 0 and modules:
                select_row = 0
                self._selected_module = modules[0][0]
            if select_row >= 0:
                self.bom_bundle_table.selectRow(select_row)
        finally:
            self._updating_tables = False

    def _render_selected_module_parts(self, res: ProjectAnalysisResult) -> None:
        pal = self._palette
        batch_sets = max(1, res.rates.batch_sets)
        parts = self._grouped_parts.get(self._selected_module or "", [])

        self._updating_tables = True
        try:
            if self._selected_module and parts:
                inc_m = sum(1 for p in parts if p.included_in_cost)
                self.detail_tabs.setTabText(
                    0, f"组件零件 · {self._selected_module} ({inc_m}/{len(parts)})"
                )
            else:
                self.detail_tabs.setTabText(0, "组件内零件明细")

            self.bom_parts_table.setRowCount(len(parts))
            select_part_row = -1
            for r, p in enumerate(parts):
                chk_item = QTableWidgetItem()
                chk_item.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                chk_item.setCheckState(
                    Qt.CheckState.Checked if p.included_in_cost else Qt.CheckState.Unchecked
                )
                chk_item.setData(Qt.ItemDataRole.UserRole, p.drawing_no)
                self.bom_parts_table.setItem(r, 0, chk_item)

                dno_item = QTableWidgetItem(p.drawing_no)
                dno_item.setData(Qt.ItemDataRole.UserRole, p.drawing_no)
                self.bom_parts_table.setItem(r, 1, dno_item)
                self.bom_parts_table.setItem(r, 2, QTableWidgetItem(p.name))
                self.bom_parts_table.setItem(r, 3, QTableWidgetItem(p.material))
                tot_qty = p.qty * batch_sets
                self.bom_parts_table.setItem(r, 4, _NumericItem(str(tot_qty), float(tot_qty)))
                self.bom_parts_table.setItem(r, 5, QTableWidgetItem(p.route_summary))
                hrs = p.total_process_hours
                self.bom_parts_table.setItem(r, 6, _NumericItem(f"{hrs:.2f}", hrs))
                sub_item = _NumericItem(f"{p.batch_cost:,.2f}", p.batch_cost)
                sub_item.setToolTip(
                    f"材料 ¥{p.material_cost:,.2f} | 加工/焊 ¥{p.machining_cost + p.welding_cost:,.2f} | "
                    f"热/表 ¥{p.heat_treat_cost + p.surface_treat_cost:,.2f}（双击跳转工艺明细）"
                )
                self.bom_parts_table.setItem(r, 7, sub_item)

                if not p.included_in_cost:
                    for c in range(1, 8):
                        cell = self.bom_parts_table.item(r, c)
                        if cell is None:
                            continue
                        font = QFont(cell.font())
                        font.setStrikeOut(c == 7)
                        cell.setFont(font)
                        cell.setForeground(QColor(pal.text_disabled))
                        cell.setToolTip("当前方案不计入总成本（双击可跳转至工艺明细）")

                if p.drawing_no == self._selected_part_dno:
                    select_part_row = r

            if select_part_row < 0 and parts:
                select_part_row = 0
                self._selected_part_dno = parts[0].drawing_no
            elif not parts:
                self._selected_part_dno = None

            if select_part_row >= 0:
                self.bom_parts_table.selectRow(select_part_row)
            else:
                self.bom_parts_table.clearSelection()
        finally:
            self._updating_tables = False
        self._update_aux_part_preview()

    def _render_waterfall_table(self, res: ProjectAnalysisResult) -> None:
        pal = self._palette
        batch_sets = max(1, res.rates.batch_sets)
        direct_base = res.direct_cost_subtotal if res.direct_cost_subtotal > 0.0 else 0.0

        def _pct(amount: float) -> str:
            return f"{amount / direct_base * 100.0:.1f}%" if direct_base > 0.0 else "-"

        rows: List[Tuple[str, float, str, str, str]] = [
            (
                "自制组件合计",
                res.self_made_cost,
                _pct(res.self_made_cost),
                f"计入 {res.included_part_types}/{res.total_part_types} 种自制件",
                "subtotal",
            ),
            (
                "外购与标准件",
                res.purchased_cost,
                _pct(res.purchased_cost),
                f"共 {len(res.purchased_items)} 项外购及标准件",
                "normal",
            ),
            (
                "整机装配调试费",
                res.final_assembly_cost,
                _pct(res.final_assembly_cost),
                f"{res.final_assembly_hours:.1f} h × ¥{res.rates.effective_assembly_rate():.0f}/h",
                "normal",
            ),
            (
                "直接成本小计",
                res.direct_cost_subtotal,
                "100.0%" if direct_base > 0.0 else "-",
                "自制组件 + 外购标准件 + 整机装配调试",
                "subtotal",
            ),
            (
                f"管理费 ({res.rates.overhead_pct:.1f}%)",
                res.overhead_cost,
                _pct(res.overhead_cost),
                "按直接成本计提",
                "normal",
            ),
            (
                f"利润 ({res.rates.profit_pct:.1f}%)",
                res.profit_cost,
                _pct(res.profit_cost),
                "按直接成本 + 管理费计提",
                "normal",
            ),
            (
                "未税报价合计",
                res.subtotal_excl_vat,
                "-",
                "直接成本 + 管理费 + 利润",
                "subtotal",
            ),
            (
                f"增值税 ({res.rates.vat_pct:.1f}%)" if res.rates.include_vat else "增值税（未含税）",
                res.vat_cost,
                "-",
                "含税报价专票" if res.rates.include_vat else "当前未勾选含税",
                "normal",
            ),
            (
                "最终含税总报价" if res.rates.include_vat else "最终未税总报价",
                res.grand_total_quote,
                "-",
                f"批量 {batch_sets} 台/套 · 方案: {res.active_scheme_name}",
                "grand",
            ),
            (
                "单台折合报价",
                res.unit_machine_quote,
                "-",
                "总报价 ÷ 生产批量",
                "grand",
            ),
        ]

        grand_bg = QColor(pal.banner_bg)
        sub_bg = QColor(pal.surface_alt_bg)

        self._updating_tables = True
        try:
            self.waterfall_table.setRowCount(len(rows))
            for r, (label, amount, pct_txt, note, kind) in enumerate(rows):
                it_lbl = QTableWidgetItem(label)
                it_amt = _NumericItem(f"¥{amount:,.2f}", amount)
                it_pct = QTableWidgetItem(pct_txt)
                it_pct.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                tip = f"{label}: ¥{amount:,.2f}\n说明：{note}"

                for col_i, item in enumerate((it_lbl, it_amt, it_pct)):
                    item.setToolTip(tip)
                    if kind == "grand":
                        f = QFont(item.font())
                        f.setBold(True)
                        item.setFont(f)
                        item.setBackground(grand_bg)
                        item.setForeground(QColor(pal.kpi_accent_fg))
                    elif kind == "subtotal":
                        f = QFont(item.font())
                        f.setBold(True)
                        item.setFont(f)
                        item.setBackground(sub_bg)
                    else:
                        item.setBackground(QBrush())
                    self.waterfall_table.setItem(r, col_i, item)
        finally:
            self._updating_tables = False

    # ------------------------------------------------------------------
    # Table Interaction Slots
    # ------------------------------------------------------------------
    def _on_bundle_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_tables or item.column() != 0:
            return
        mod_name = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
        if not mod_name:
            return
        prev_state = self._module_check_states.get(mod_name, Qt.CheckState.Checked)
        include_all = prev_state != Qt.CheckState.Checked
        target_state = Qt.CheckState.Checked if include_all else Qt.CheckState.Unchecked
        self._module_check_states[mod_name] = target_state
        self._updating_tables = True
        try:
            item.setCheckState(target_state)
        finally:
            self._updating_tables = False
        # Defer emission so MainWindow.recalculate() never replaces/deletes the sender item mid-itemChanged.
        QTimer.singleShot(
            0,
            lambda _m=mod_name, _inc=include_all: (
                self.component_inclusion_toggled.emit(_m, _inc)
                if shiboken6.isValid(self)
                else None
            ),
        )

    def _on_bundle_selection_changed(self) -> None:
        if self._updating_tables or self._result is None:
            return
        row = self.bom_bundle_table.currentRow()
        if row < 0:
            return
        it = self.bom_bundle_table.item(row, 1)
        if it is None:
            return
        mod_name = str(it.data(Qt.ItemDataRole.UserRole) or it.text()).strip()
        if mod_name == self._selected_module:
            return
        self._selected_module = mod_name
        self._render_selected_module_parts(self._result)

    def _on_part_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_tables or item.column() != 0:
            return
        dno = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
        if not dno:
            return
        checked = item.checkState() == Qt.CheckState.Checked
        # Defer emission so MainWindow.recalculate() never replaces/deletes the sender item mid-itemChanged.
        QTimer.singleShot(
            0,
            lambda _d=dno, _c=checked: (
                self.part_inclusion_toggled.emit(_d, _c)
                if shiboken6.isValid(self)
                else None
            ),
        )

    def _on_part_selection_changed(self) -> None:
        if self._updating_tables or self._result is None:
            return
        row = self.bom_parts_table.currentRow()
        if row < 0:
            self._selected_part_dno = None
            self._update_aux_part_preview()
            return
        it = self.bom_parts_table.item(row, 1)
        if it is None:
            return
        dno = str(it.data(Qt.ItemDataRole.UserRole) or it.text()).strip()
        if dno == self._selected_part_dno:
            return
        self._selected_part_dno = dno or None
        self._update_aux_part_preview()

    def _find_selected_part(self) -> Optional[PartItem]:
        if self._result is None or not self._selected_part_dno:
            return None
        for p in self._grouped_parts.get(self._selected_module or "", []):
            if p.drawing_no == self._selected_part_dno:
                return p
        for p in self._result.parts:
            if p.drawing_no == self._selected_part_dno:
                return p
        return None

    def _is_aux_preview_image_visible(self) -> bool:
        return self.is_aux_panel_visible() and self.aux_tabs.currentIndex() == 1

    def _on_aux_tab_changed(self, idx: int) -> None:
        if idx == 1 and self._aux_preview_image_dirty and self.is_aux_panel_visible():
            self._update_aux_part_preview()

    def _resolve_blueprint_for_part(self, part: PartItem) -> Optional[Path]:
        if self._blueprint_resolver is not None:
            return self._blueprint_resolver(part)
        raw = str(part.upright_image or part.blueprint_path or "").strip()
        if not is_safe_blueprint_file(raw):
            return None
        try:
            return Path(raw).resolve()
        except OSError:
            return None

    def _render_aux_part_steps(
        self,
        part: Optional[PartItem],
        rates: Optional[ShopRatesConfig],
    ) -> None:
        steps: List[ProcessStep] = list(part.process_steps) if part is not None else []
        pal = self._palette
        self._updating_tables = True
        try:
            self.aux_steps_table.setRowCount(len(steps))
            for r, step in enumerate(steps):
                it_no = QTableWidgetItem(str(step.step_no))
                it_no.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                it_name = QTableWidgetItem(step.name)

                if step.equipment_code:
                    wc_eq = f"{step.workcenter} · {step.equipment_code}"
                else:
                    wc_eq = step.workcenter or step.equipment
                it_wc = QTableWidgetItem(wc_eq)

                if step.step_type == "inhouse":
                    it_hrs: QTableWidgetItem = _NumericItem(
                        f"{step.total_hours:.2f}", step.total_hours
                    )
                else:
                    it_hrs = QTableWidgetItem("-")
                    it_hrs.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                it_cost = _NumericItem(f"¥{step.cost_rmb:,.2f}", step.cost_rmb)

                if step.step_type == "inhouse":
                    rate_line = (
                        f"费率: ¥{step.effective_rate(rates):,.2f}/h ({step.rate_source_label(rates)})"
                        if rates is not None
                        else "类型: 厂内自制"
                    )
                elif step.step_type == "subcontract_ht":
                    rate_line = "类型: 外协热处理"
                else:
                    rate_line = "类型: 外协表面处理"

                tip_lines = [
                    f"工序 {step.step_no}: {step.name}",
                    f"工种: {step.workcenter or '-'} | 设备: {step.equipment or step.equipment_code or '-'}",
                ]
                if step.step_type == "inhouse":
                    tip_lines.append(
                        f"准备: {step.setup_minutes:.1f} min | 单件: {step.run_minutes_per_unit:.1f} min | 总工时: {step.total_hours:.2f} h"
                    )
                tip_lines.append(f"{rate_line} | 费用: ¥{step.cost_rmb:,.2f}")
                if step.description:
                    tip_lines.append(f"说明: {step.description}")
                tip = "\n".join(tip_lines)

                row_bg: Optional[QColor] = None
                if step.step_type == "subcontract_ht":
                    row_bg = QColor(pal.subcontract_ht_bg)
                elif step.step_type == "subcontract_sf":
                    row_bg = QColor(pal.subcontract_sf_bg)

                for col_i, item in enumerate((it_no, it_name, it_wc, it_hrs, it_cost)):
                    item.setToolTip(tip)
                    if row_bg is not None:
                        item.setBackground(row_bg)
                    else:
                        item.setBackground(QBrush())
                    self.aux_steps_table.setItem(r, col_i, item)
        finally:
            self._updating_tables = False

    def _update_aux_part_preview(self) -> None:
        part = self._find_selected_part()
        if part is None or self._result is None:
            self._preview_part_dno = None
            self._aux_preview_image_dirty = False
            self.aux_tabs.setTabText(1, "工艺明细与蓝图")
            self.lbl_aux_part_title.setText("请选择左侧零件")
            self.lbl_aux_part_meta.setText("点击左侧组件内零件即可查看材料、重量、蓝图与成本构成。")
            self.lbl_aux_part_cost.setText("")
            self.btn_aux_edit_process.setEnabled(False)
            self._render_aux_part_steps(None, None)
            if self.aux_blueprint_viewer.current_image_path() or self.aux_blueprint_viewer.has_image():
                self.aux_blueprint_viewer.set_image(None, title="", rotation_deg=0)
            return

        self.aux_tabs.setTabText(1, f"工艺明细 ({len(part.process_steps)}道)")
        self._render_aux_part_steps(part, self._result.rates)

        batch_sets = max(1, self._result.rates.batch_sets)
        tot_qty = part.qty * batch_sets
        inc_txt = "计入报价" if part.included_in_cost else "已移出报价"
        self.lbl_aux_part_title.setText(f"{part.drawing_no} — {part.name}")
        self.lbl_aux_part_meta.setText(
            f"材料: {part.material or '-'}  |  数量: {tot_qty} 件 ({part.qty}件/套)  |  "
            f"单重: {part.effective_weight_kg:.2f} kg  |  状态: {inc_txt}"
        )

        mach_weld = part.machining_cost + part.welding_cost
        ht_sf = part.heat_treat_cost + part.surface_treat_cost
        self.lbl_aux_part_cost.setText(
            f"材料 ¥{part.material_cost:,.2f}  |  加工/铆焊 ¥{mach_weld:,.2f}  |  "
            f"热/表 ¥{ht_sf:,.2f}  |  小计 ¥{part.batch_cost:,.2f}"
        )
        self.btn_aux_edit_process.setEnabled(True)

        if not self._is_aux_preview_image_visible():
            self._aux_preview_image_dirty = True
            return

        bp_path = self._resolve_blueprint_for_part(part)
        new_img_str = str(bp_path) if bp_path is not None else ""
        same_part_same_img = (
            self._preview_part_dno == part.drawing_no
            and new_img_str == self.aux_blueprint_viewer.current_image_path()
        )
        self._preview_part_dno = part.drawing_no
        self._aux_preview_image_dirty = False
        if not same_part_same_img:
            self.aux_blueprint_viewer.set_image(
                new_img_str or None,
                title=f"{part.drawing_no} {part.name}",
                rotation_deg=0,
            )

    def _on_aux_edit_process_clicked(self) -> None:
        if self._selected_part_dno:
            self.jump_to_part_requested.emit(self._selected_part_dno)

    def _on_quick_rate_edited(self) -> None:
        if self._syncing_quick_rates:
            return
        self.quick_quote_rates_changed.emit({
            "batch_sets": int(self.sp_quick_batch.value()),
            "overhead_pct": float(self.sp_quick_overhead.value()),
            "profit_pct": float(self.sp_quick_profit.value()),
            "vat_pct": float(self.sp_quick_vat.value()),
            "include_vat": bool(self.chk_quick_include_vat.isChecked()),
            "final_assembly_hours_per_set": float(self.sp_quick_assembly_h.value()),
        })

    def _on_part_double_clicked(self, row: int, _col: int) -> None:
        it = self.bom_parts_table.item(row, 1)
        if it is None:
            return
        dno = str(it.data(Qt.ItemDataRole.UserRole) or it.text()).strip()
        if dno:
            self.jump_to_part_requested.emit(dno)
