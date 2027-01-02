"""Tab 3: 5-subtab Foundation Preset Center (equipment, materials, treatments, standard operations, capacities & live summary)."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from mfg_quote import ALL_STEP_WORKCENTERS, CONFIG_DIR, WORKCENTER_ORDER
from mfg_quote.gui.equipment_media import (
    EquipmentImageZoomDialog,
    import_custom_equipment_image,
    load_equipment_icon,
    load_equipment_pixmap,
)
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import (
    MATERIAL_CATEGORY_ORDER,
    EquipmentPreset,
    MaterialPreset,
    OperationPreset,
    ProjectAnalysisResult,
    ShopRatesConfig,
    TreatmentPreset,
    WorkcenterConfig,
    default_equipment_image_relpath,
)


_STEP_TYPE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("自制工序", "inhouse"),
    ("外协热处理", "subcontract_ht"),
    ("外协表面处理", "subcontract_sf"),
)

_TREAT_KIND_OPTIONS: tuple[tuple[str, str], ...] = (
    ("热处理", "heat_treat"),
    ("表面处理", "surface_treat"),
)


def _configure_table_spinbox(sp: QAbstractSpinBox) -> None:
    """Configure table-embedded spinboxes with hidden arrows, right alignment, and compact QSS hook."""
    sp.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
    sp.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    sp.setProperty("inTable", True)


class RateSettingsWidget(QWidget):
    """Tab 3: 5-subtab Foundation Preset Center with 3 factory profiles, bundle import/export, and live cost summary."""

    rates_changed = Signal(object)  # ShopRatesConfig

    def __init__(
        self,
        config_dir: Optional[Path] = None,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.config_dir = config_dir or CONFIG_DIR
        self._current_preset_name = "车间实务工种费率"
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._loading = False
        self._syncing_op_row = False
        self._syncing_mat_card = False
        self._mat_card_loaded_row = -1
        self._tables_populated: bool = False
        self._pending_rates: Optional[ShopRatesConfig] = None

        self._build_ui()
        self.apply_theme(self._palette)
        if not defer_initial_load:
            self.load_rates(ShopRatesConfig.workshop_standard_rates())

    def ensure_tables_populated(self) -> None:
        """Populate the 5 foundation tables lazily if initial load was deferred."""
        if not self._tables_populated:
            cfg = self._pending_rates if self._pending_rates is not None else ShopRatesConfig.workshop_standard_rates()
            self.load_rates(cfg, defer_tables=False)

    def showEvent(self, event) -> None:  # type: ignore[override]
        self.ensure_tables_populated()
        super().showEvent(event)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        # Top profile & action bar
        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)
        self.btn_workshop = QPushButton("车间实务基准（默认）")
        self.btn_flat40 = QPushButton("工厂内部平价 ¥40/h")
        self.btn_high_tier = QPushButton("一线外协高配")
        for preset_btn in (self.btn_workshop, self.btn_flat40, self.btn_high_tier):
            preset_btn.setProperty("presetBtn", "true")
            preset_btn.setProperty("presetActive", "false")
        self.btn_apply = QPushButton("应用并重算总成本")
        self.btn_apply.setObjectName("softAccentBtn")
        self.btn_save = QPushButton("保存全部基础参数")
        self.btn_export_bundle = QPushButton("导出参数包")
        self.btn_import_bundle = QPushButton("导入参数包")

        # Backward-compatible attribute aliases
        self.btn_market = self.btn_workshop
        self.btn_load = self.btn_import_bundle

        self.btn_workshop.clicked.connect(self.apply_workshop_preset)
        self.btn_flat40.clicked.connect(self.apply_flat40_preset)
        self.btn_high_tier.clicked.connect(self.apply_high_tier_preset)
        self.btn_apply.clicked.connect(self.emit_current_rates)
        self.btn_save.clicked.connect(self._on_save_clicked)
        self.btn_export_bundle.clicked.connect(self._on_export_bundle_clicked)
        self.btn_import_bundle.clicked.connect(self._on_import_bundle_clicked)

        for btn in (
            self.btn_workshop,
            self.btn_flat40,
            self.btn_high_tier,
            self.btn_apply,
            self.btn_save,
            self.btn_export_bundle,
            self.btn_import_bundle,
        ):
            btn.setProperty("compact", "true")
            btn.setIconSize(QSize(14, 14))
            top_bar.addWidget(btn)
        top_bar.addStretch(1)
        self.preset_label = QLabel("")
        self.preset_label.setObjectName("badgeAuto")
        top_bar.addWidget(self.preset_label)
        outer.addLayout(top_bar)

        # 5 Clean Sub-Tabs (no cramped infinite scroll)
        self.sub_tabs = QTabWidget()
        self.sub_tabs.setIconSize(QSize(14, 14))
        sub_bar = self.sub_tabs.tabBar()
        sub_bar.setUsesScrollButtons(False)
        sub_bar.setElideMode(Qt.TextElideMode.ElideRight)
        sub_bar.setExpanding(False)
        self.sub_tabs.addTab(self._build_subtab_equipment(), "设备与机时库")
        self.sub_tabs.addTab(self._build_subtab_materials(), "材料与基础加工库")
        self.sub_tabs.addTab(self._build_subtab_treatments(), "热处理与表面处理库")
        self.sub_tabs.addTab(self._build_subtab_operations(), "标准工序模板库")
        self.sub_tabs.addTab(self._build_subtab_capacity_summary(), "报价费率与汇总")
        outer.addWidget(self.sub_tabs, 1)

    def _build_subtab_equipment(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        self.btn_add_equip = QPushButton("新增设备")
        self.btn_add_equip.setObjectName("primaryBtn")
        self.btn_del_equip = QPushButton("删除选中设备")
        self.btn_del_equip.setObjectName("mutedDangerBtn")
        self.btn_reset_equip = QPushButton("恢复默认设备库")
        self.btn_save_equip = QPushButton("保存设备库")
        self.btn_save_equip.setObjectName("")
        self.btn_import_equip = QPushButton("导入设备库")

        self.btn_add_equip.clicked.connect(self.add_equipment_row)
        self.btn_del_equip.clicked.connect(self.delete_selected_equipment_row)
        self.btn_reset_equip.clicked.connect(self.reset_default_equipment_catalog)
        self.btn_save_equip.clicked.connect(self._on_save_equip_clicked)
        self.btn_import_equip.clicked.connect(self._on_import_equip_clicked)

        for btn in (
            self.btn_add_equip,
            self.btn_del_equip,
            self.btn_reset_equip,
            self.btn_save_equip,
            self.btn_import_equip,
        ):
            btn.setProperty("compact", "true")
            btn.setIconSize(QSize(14, 14))
            bar.addWidget(btn)
        hint = QLabel("提示：修改设备机时价格后点击「应用并重算总成本」，全项目调用该设备的工序将同步联动更新。")
        hint.setObjectName("mutedLabel")
        hint.setMinimumWidth(0)
        hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hint.setToolTip(hint.text())
        bar.addWidget(hint, 1)
        lay.addLayout(bar)

        self.equip_splitter = QSplitter(Qt.Orientation.Horizontal)

        self.equip_table = QTableWidget(0, 6)
        self.equip_table.setHorizontalHeaderLabels([
            "设备图",
            "设备编码",
            "设备名称",
            "所属工种",
            "机时价格(元/h)",
            "适用范围与参数说明",
        ])
        self.equip_table.setAlternatingRowColors(True)
        self.equip_table.setShowGrid(False)
        self.equip_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.equip_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.equip_table.setIconSize(QSize(68, 50))
        self.equip_table.verticalHeader().setDefaultSectionSize(58)
        self.equip_table.verticalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.equip_table.itemChanged.connect(self._on_equip_table_item_changed)
        self.equip_table.itemSelectionChanged.connect(self._refresh_equip_preview_card)
        self.equip_table.cellDoubleClicked.connect(self._on_equip_cell_double_clicked)

        eq_hdr = self.equip_table.horizontalHeader()
        eq_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        eq_hdr.resizeSection(0, 82)
        eq_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        eq_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        eq_hdr.resizeSection(2, 200)
        eq_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        eq_hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        eq_hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.equip_splitter.addWidget(self.equip_table)

        # Right preview / upload card (~320px)
        self.equip_preview_card = QFrame()
        self.equip_preview_card.setObjectName("inspectorPanel")
        self.equip_preview_card.setMinimumWidth(312)
        self.equip_preview_card.setMaximumWidth(380)
        card_lay = QVBoxLayout(self.equip_preview_card)
        card_lay.setContentsMargins(10, 10, 10, 10)
        card_lay.setSpacing(8)

        card_hdr = QLabel("选中设备实景预览")
        card_hdr.setObjectName("sectionHint")
        card_lay.addWidget(card_hdr)

        self.equip_preview_img = QLabel("暂无设备图片")
        self.equip_preview_img.setObjectName("equipPreviewFrame")
        self.equip_preview_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.equip_preview_img.setFixedSize(290, 218)
        card_lay.addWidget(self.equip_preview_img, 0, Qt.AlignmentFlag.AlignHCenter)

        self.equip_preview_title = QLabel("未选中设备")
        self.equip_preview_title.setObjectName("panelTitle")
        self.equip_preview_title.setWordWrap(True)
        card_lay.addWidget(self.equip_preview_title)

        badge_row = QHBoxLayout()
        self.equip_preview_badge = QLabel("")
        self.equip_preview_badge.setObjectName("badgeAuto")
        badge_row.addWidget(self.equip_preview_badge)
        badge_row.addStretch(1)
        card_lay.addLayout(badge_row)

        self.equip_preview_notes = QLabel("")
        self.equip_preview_notes.setObjectName("metaCard")
        self.equip_preview_notes.setWordWrap(True)
        self.equip_preview_notes.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        card_lay.addWidget(self.equip_preview_notes, 1)

        btn_grid = QGridLayout()
        btn_grid.setSpacing(6)
        self.btn_zoom_equip_img = QPushButton("放大查看")
        self.btn_upload_equip_img = QPushButton("更换实拍图")
        self.btn_upload_equip_img.setObjectName("")
        self.btn_reset_equip_img = QPushButton("恢复默认图")
        self.btn_clear_equip_img = QPushButton("清除图片")
        self.btn_clear_equip_img.setObjectName("mutedDangerBtn")

        self.btn_zoom_equip_img.clicked.connect(self._on_zoom_equip_img_clicked)
        self.btn_upload_equip_img.clicked.connect(self._on_upload_equip_img_clicked)
        self.btn_reset_equip_img.clicked.connect(self.restore_selected_equipment_default_image)
        self.btn_clear_equip_img.clicked.connect(self.clear_selected_equipment_image)

        for b in (
            self.btn_zoom_equip_img,
            self.btn_upload_equip_img,
            self.btn_reset_equip_img,
            self.btn_clear_equip_img,
        ):
            b.setProperty("compact", "true")
            b.setIconSize(QSize(13, 13))

        btn_grid.addWidget(self.btn_zoom_equip_img, 0, 0)
        btn_grid.addWidget(self.btn_upload_equip_img, 0, 1)
        btn_grid.addWidget(self.btn_reset_equip_img, 1, 0)
        btn_grid.addWidget(self.btn_clear_equip_img, 1, 1)
        card_lay.addLayout(btn_grid)

        self.equip_splitter.addWidget(self.equip_preview_card)
        self.equip_splitter.setStretchFactor(0, 1)
        self.equip_splitter.setStretchFactor(1, 0)
        self.equip_splitter.setSizes([1060, 320])
        lay.addWidget(self.equip_splitter, 1)
        return tab

    def _build_subtab_materials(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        self.btn_add_mat = QPushButton("新增材料")
        self.btn_add_mat.setObjectName("primaryBtn")
        self.btn_del_mat = QPushButton("删除选中材料")
        self.btn_del_mat.setObjectName("mutedDangerBtn")
        self.btn_reset_mat = QPushButton("恢复默认材料库")
        self.btn_save_mat = QPushButton("保存材料库")
        self.btn_save_mat.setObjectName("")
        self.btn_import_mat = QPushButton("导入材料库")

        self.btn_add_mat.clicked.connect(self.add_material_row)
        self.btn_del_mat.clicked.connect(self.delete_selected_material_row)
        self.btn_reset_mat.clicked.connect(self.reset_default_material_catalog)
        self.btn_save_mat.clicked.connect(self._on_save_mat_clicked)
        self.btn_import_mat.clicked.connect(self._on_import_mat_clicked)

        for btn in (
            self.btn_add_mat,
            self.btn_del_mat,
            self.btn_reset_mat,
            self.btn_save_mat,
            self.btn_import_mat,
        ):
            btn.setProperty("compact", "true")
            btn.setIconSize(QSize(14, 14))
            bar.addWidget(btn)
        hint = QLabel("可维护工时难度系数、默认毛坯形式、备料工艺与基础加工要点（选中行在右侧设定）。")
        hint.setObjectName("mutedLabel")
        hint.setMinimumWidth(0)
        hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hint.setToolTip(hint.text())
        bar.addWidget(hint, 1)
        lay.addLayout(bar)

        self.mat_splitter = QSplitter(Qt.Orientation.Horizontal)

        self.mat_table = QTableWidget(0, 9)
        self.mat_table.setHorizontalHeaderLabels([
            "材料编码",
            "材料名称",
            "类别",
            "匹配关键词",
            "密度(g/cm³)",
            "单价(元/kg)",
            "毛坯系数",
            "工时系数",
            "默认毛坯形式",
        ])
        self.mat_table.setAlternatingRowColors(True)
        self.mat_table.setShowGrid(False)
        self.mat_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.mat_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.mat_table.verticalHeader().setDefaultSectionSize(32)
        self.mat_table.verticalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mat_table.itemSelectionChanged.connect(self._refresh_mat_machining_card)
        self.mat_table.itemChanged.connect(self._on_mat_table_item_changed)

        hdr = self.mat_table.horizontalHeader()
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        for c, w in ((0, 136), (1, 138), (3, 128), (4, 72), (5, 74), (6, 66), (7, 66)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            hdr_item = self.mat_table.horizontalHeaderItem(c)
            hdr_need = (hdr.fontMetrics().horizontalAdvance(hdr_item.text()) + 16) if hdr_item else w
            hdr.resizeSection(c, max(w, hdr_need))
        hdr.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        self.mat_splitter.addWidget(self.mat_table)

        # Right base machining inspector card wrapped in QScrollArea
        self.mat_card_scroll = QScrollArea()
        self.mat_card_scroll.setWidgetResizable(True)
        self.mat_card_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.mat_card_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.mat_card_scroll.setMinimumWidth(280)
        self.mat_card_scroll.setMaximumWidth(400)

        self.mat_machining_card = QFrame()
        self.mat_machining_card.setObjectName("inspectorPanel")
        self.mat_machining_card.setMinimumWidth(264)
        card_lay = QVBoxLayout(self.mat_machining_card)
        card_lay.setContentsMargins(10, 10, 10, 10)
        card_lay.setSpacing(8)

        self.mat_card_title = QLabel("选中材料基础加工设定")
        self.mat_card_title.setObjectName("sectionHint")
        card_lay.addWidget(self.mat_card_title)

        badge_row = QHBoxLayout()
        self.mat_card_badge = QLabel("")
        self.mat_card_badge.setObjectName("badgeAuto")
        badge_row.addWidget(self.mat_card_badge)
        badge_row.addStretch(1)
        card_lay.addLayout(badge_row)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.mat_blank_form_edit = QLineEdit()
        self.mat_blank_form_edit.setPlaceholderText("如：圆钢/锻坯毛坯、砂型铸造毛坯")
        self.mat_blank_form_edit.textChanged.connect(self._on_mat_card_edited)

        self.mat_pre_process_edit = QLineEdit()
        self.mat_pre_process_edit.setPlaceholderText("如：带锯定尺下料与粗加工留量")
        self.mat_pre_process_edit.textChanged.connect(self._on_mat_card_edited)

        self.mat_default_ht_combo = QComboBox()
        self.mat_default_ht_combo.setEditable(True)
        self.mat_default_ht_combo.addItem("按图纸/无默认", "")
        self.mat_default_ht_combo.currentTextChanged.connect(self._on_mat_card_edited)
        self.mat_default_ht_combo.editTextChanged.connect(self._on_mat_card_edited)

        self.mat_default_sf_combo = QComboBox()
        self.mat_default_sf_combo.setEditable(True)
        self.mat_default_sf_combo.addItem("按图纸/无默认", "")
        self.mat_default_sf_combo.currentTextChanged.connect(self._on_mat_card_edited)
        self.mat_default_sf_combo.editTextChanged.connect(self._on_mat_card_edited)

        self.mat_machining_notes_edit = QPlainTextEdit()
        self.mat_machining_notes_edit.setPlaceholderText("填写该材料的切削、冷却、磨削或防变形要点（将写入工艺卡）")
        self.mat_machining_notes_edit.setFixedHeight(88)
        self.mat_machining_notes_edit.textChanged.connect(self._on_mat_card_edited)

        self.mat_notes_edit = QLineEdit()
        self.mat_notes_edit.setPlaceholderText("典型适用零件与采购备注")
        self.mat_notes_edit.textChanged.connect(self._on_mat_card_edited)

        form.addRow("默认毛坯形式:", self.mat_blank_form_edit)
        form.addRow("备料/前道工艺:", self.mat_pre_process_edit)
        form.addRow("默认热处理:", self.mat_default_ht_combo)
        form.addRow("默认表面处理:", self.mat_default_sf_combo)
        form.addRow("采购/适用备注:", self.mat_notes_edit)
        card_lay.addLayout(form)

        notes_hdr = QLabel("基础加工工艺要点（写入工艺卡）:")
        notes_hdr.setObjectName("mutedLabel")
        card_lay.addWidget(notes_hdr)
        card_lay.addWidget(self.mat_machining_notes_edit)

        card_hint = QLabel(
            "说明：修改后点击「应用并重算总成本」或「保存材料库」立即生效。"
            "默认热处理/表面处理仅在图纸未显式指定且未标注免处理时自动套用。"
        )
        card_hint.setObjectName("mutedLabel")
        card_hint.setWordWrap(True)
        card_lay.addWidget(card_hint)
        card_lay.addStretch(1)

        self.mat_card_scroll.setWidget(self.mat_machining_card)
        self.mat_splitter.addWidget(self.mat_card_scroll)
        self.mat_splitter.setStretchFactor(0, 1)
        self.mat_splitter.setStretchFactor(1, 0)
        self.mat_splitter.setSizes([1020, 330])
        lay.addWidget(self.mat_splitter, 1)
        return tab

    def _build_subtab_treatments(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        self.btn_add_treat = QPushButton("新增外协工艺")
        self.btn_add_treat.setObjectName("primaryBtn")
        self.btn_del_treat = QPushButton("删除选中工艺")
        self.btn_del_treat.setObjectName("mutedDangerBtn")
        self.btn_reset_treat = QPushButton("恢复默认外协库")
        self.btn_save_treat = QPushButton("保存热/表处理库")
        self.btn_save_treat.setObjectName("")
        self.btn_import_treat = QPushButton("导入热/表处理库")

        self.btn_add_treat.clicked.connect(self.add_treatment_row)
        self.btn_del_treat.clicked.connect(self.delete_selected_treatment_row)
        self.btn_reset_treat.clicked.connect(self.reset_default_treatment_catalog)
        self.btn_save_treat.clicked.connect(self._on_save_treat_clicked)
        self.btn_import_treat.clicked.connect(self._on_import_treat_clicked)

        for btn in (
            self.btn_add_treat,
            self.btn_del_treat,
            self.btn_reset_treat,
            self.btn_save_treat,
            self.btn_import_treat,
        ):
            btn.setProperty("compact", "true")
            btn.setIconSize(QSize(14, 14))
            bar.addWidget(btn)
        hint = QLabel("每种外协工艺均可独立配置单价(元/kg)、起炉/起槽最低批费(元)与外协周期(天)。")
        hint.setObjectName("mutedLabel")
        hint.setMinimumWidth(0)
        hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hint.setToolTip(hint.text())
        bar.addWidget(hint, 1)
        lay.addLayout(bar)

        self.treat_table = QTableWidget(0, 8)
        self.treat_table.setHorizontalHeaderLabels([
            "工艺代码",
            "工艺名称",
            "类别(热处理/表面处理)",
            "匹配关键词",
            "单价(元/kg)",
            "最低批费(元)",
            "周期(天)",
            "说明",
        ])
        self.treat_table.setAlternatingRowColors(True)
        self.treat_table.setShowGrid(False)
        self.treat_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.treat_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.treat_table.verticalHeader().setDefaultSectionSize(32)
        self.treat_table.verticalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.treat_table.itemChanged.connect(self._on_treat_table_item_changed)

        hdr = self.treat_table.horizontalHeader()
        for c in (0, 2, 4, 5, 6):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        for c, w in ((1, 185), (3, 175)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(c, w)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.treat_table, 1)
        return tab

    def _build_subtab_operations(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        self.btn_add_op = QPushButton("新增工序模板")
        self.btn_add_op.setObjectName("primaryBtn")
        self.btn_del_op = QPushButton("删除选中模板")
        self.btn_del_op.setObjectName("mutedDangerBtn")
        self.btn_reset_op = QPushButton("恢复默认工序库")
        self.btn_save_op = QPushButton("保存工序模板库")
        self.btn_save_op.setObjectName("")
        self.btn_import_op = QPushButton("导入工序模板库")

        self.btn_add_op.clicked.connect(self.add_operation_row)
        self.btn_del_op.clicked.connect(self.delete_selected_operation_row)
        self.btn_reset_op.clicked.connect(self.reset_default_operation_presets)
        self.btn_save_op.clicked.connect(self._on_save_op_clicked)
        self.btn_import_op.clicked.connect(self._on_import_op_clicked)

        for btn in (
            self.btn_add_op,
            self.btn_del_op,
            self.btn_reset_op,
            self.btn_save_op,
            self.btn_import_op,
        ):
            btn.setProperty("compact", "true")
            btn.setIconSize(QSize(14, 14))
            bar.addWidget(btn)
        hint = QLabel("在「1. 零件复审工作台」中点击「标准工序库」可直接一键调用此处预置模板。")
        hint.setObjectName("mutedLabel")
        hint.setMinimumWidth(0)
        hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hint.setToolTip(hint.text())
        bar.addWidget(hint, 1)
        lay.addLayout(bar)

        self.op_table = QTableWidget(0, 8)
        self.op_table.setHorizontalHeaderLabels([
            "模板编码",
            "工序名称",
            "类型",
            "默认工种",
            "默认调用设备",
            "默认准备(分)",
            "默认单件(分)",
            "标准工序内容",
        ])
        self.op_table.setAlternatingRowColors(True)
        self.op_table.setShowGrid(False)
        self.op_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.op_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.op_table.verticalHeader().setDefaultSectionSize(32)
        self.op_table.verticalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)

        hdr = self.op_table.horizontalHeader()
        for c in (0, 2, 3, 5, 6):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        for c, w in ((1, 160), (4, 210)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(c, w)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.op_table, 1)
        return tab

    def _build_subtab_capacity_summary(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        grid = QGridLayout(body)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setSpacing(10)

        # Live Total Cost & Quotation Summary Waterfall
        summary_box = QGroupBox("实时整机总成本与商业报价汇总")
        sum_lay = QVBoxLayout(summary_box)
        self.summary_table = QTableWidget(0, 4)
        self.summary_table.setHorizontalHeaderLabels(["核算项目", "金额 (RMB)", "占直接成本比", "说明"])
        self.summary_table.setAlternatingRowColors(True)
        self.summary_table.setShowGrid(False)
        self.summary_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.summary_table.setMaximumHeight(240)
        s_hdr = self.summary_table.horizontalHeader()
        s_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for c in (0, 1, 2):
            s_hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        sum_lay.addWidget(self.summary_table)
        grid.addWidget(summary_box, 0, 0, 1, 2)

        # Commercial quotation & final assembly parameters
        comm_box = QGroupBox("商业报价与整机装配参数")
        comm_form = QFormLayout(comm_box)

        self.batch_sets_spin = QSpinBox()
        self.batch_sets_spin.setRange(1, 500)
        self.batch_sets_spin.setKeyboardTracking(False)

        self.overhead_spin = QDoubleSpinBox()
        self.overhead_spin.setRange(0.0, 100.0)
        self.overhead_spin.setSuffix(" %")
        self.overhead_spin.setDecimals(1)
        self.overhead_spin.setKeyboardTracking(False)

        self.profit_spin = QDoubleSpinBox()
        self.profit_spin.setRange(0.0, 100.0)
        self.profit_spin.setSuffix(" %")
        self.profit_spin.setDecimals(1)
        self.profit_spin.setKeyboardTracking(False)

        self.vat_spin = QDoubleSpinBox()
        self.vat_spin.setRange(0.0, 30.0)
        self.vat_spin.setSuffix(" %")
        self.vat_spin.setDecimals(1)
        self.vat_spin.setKeyboardTracking(False)

        self.include_vat_chk = QCheckBox("最终报价包含增值税")

        self.final_asm_spin = QDoubleSpinBox()
        self.final_asm_spin.setRange(0.0, 500.0)
        self.final_asm_spin.setSuffix(" h/台")
        self.final_asm_spin.setDecimals(1)
        self.final_asm_spin.setKeyboardTracking(False)

        comm_form.addRow("生产批量 (台/套):", self.batch_sets_spin)
        comm_form.addRow("制造与管理费率:", self.overhead_spin)
        comm_form.addRow("企业利润率:", self.profit_spin)
        comm_form.addRow("增值税率:", self.vat_spin)
        comm_form.addRow("税务选项:", self.include_vat_chk)
        comm_form.addRow("整机装配试车工时:", self.final_asm_spin)
        grid.addWidget(comm_box, 1, 0)

        # Procurement & subcontract lead times / fallback lot minimums
        lead_box = QGroupBox("采购/外协排程周期与默认最低批费")
        lead_form = QFormLayout(lead_box)

        self.proc_lead_spin = QDoubleSpinBox()
        self.proc_lead_spin.setRange(0.0, 60.0)
        self.proc_lead_spin.setSuffix(" 工作日")
        self.proc_lead_spin.setDecimals(1)
        self.proc_lead_spin.setKeyboardTracking(False)

        self.ht_lead_spin = QDoubleSpinBox()
        self.ht_lead_spin.setRange(0.0, 30.0)
        self.ht_lead_spin.setSuffix(" 工作日")
        self.ht_lead_spin.setDecimals(1)
        self.ht_lead_spin.setKeyboardTracking(False)

        self.sf_lead_spin = QDoubleSpinBox()
        self.sf_lead_spin.setRange(0.0, 30.0)
        self.sf_lead_spin.setSuffix(" 工作日")
        self.sf_lead_spin.setDecimals(1)
        self.sf_lead_spin.setKeyboardTracking(False)

        self.ht_min_spin = QDoubleSpinBox()
        self.ht_min_spin.setRange(0.0, 5000.0)
        self.ht_min_spin.setSuffix(" 元/批")
        self.ht_min_spin.setDecimals(1)
        self.ht_min_spin.setKeyboardTracking(False)

        self.sf_min_spin = QDoubleSpinBox()
        self.sf_min_spin.setRange(0.0, 5000.0)
        self.sf_min_spin.setSuffix(" 元/批")
        self.sf_min_spin.setDecimals(1)
        self.sf_min_spin.setKeyboardTracking(False)

        lead_form.addRow("备料采购提前期:", self.proc_lead_spin)
        lead_form.addRow("外协热处理默认周期:", self.ht_lead_spin)
        lead_form.addRow("外协表面处理默认周期:", self.sf_lead_spin)
        lead_form.addRow("热处理兜底最低批费:", self.ht_min_spin)
        lead_form.addRow("表面处理兜底最低批费:", self.sf_min_spin)
        grid.addWidget(lead_box, 1, 1)

        # 8 Workcenters table
        wc_box = QGroupBox("8 大车间工种默认小时费率与产能配置")
        wc_lay = QVBoxLayout(wc_box)
        self.wc_table = QTableWidget(len(WORKCENTER_ORDER), 6)
        self.wc_table.setHorizontalHeaderLabels([
            "工种/工作中心",
            "默认小时费率 (元/h)",
            "设备/工位数",
            "日班工时 (h)",
            "有效效率 (0~1)",
            "默认设备型号说明",
        ])
        self.wc_table.setAlternatingRowColors(True)
        self.wc_table.setShowGrid(False)
        hdr = self.wc_table.horizontalHeader()
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for c in range(5):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.wc_table.setMinimumHeight(290)
        wc_lay.addWidget(self.wc_table)
        grid.addWidget(wc_box, 2, 0, 1, 2)

        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        return tab

    # ------------------------------------------------------------------
    # Live Cost Summary Waterfall
    # ------------------------------------------------------------------
    def update_cost_summary(self, res: ProjectAnalysisResult) -> None:
        direct = res.direct_cost_subtotal or 1.0
        final_lbl = "最终含税总报价" if res.rates.include_vat else "最终未税总报价"
        rows = [
            (
                "一、自制件核算总成本",
                res.self_made_cost,
                res.self_made_cost / direct * 100.0,
                f"材料 ¥{res.total_material_cost:,.0f} + 机加 ¥{res.total_machining_cost:,.0f} + 铆焊 ¥{res.total_welding_cost:,.0f} + 热/表 ¥{res.total_heat_treat_cost + res.total_surface_treat_cost:,.0f} + 其他 ¥{res.total_extra_cost:,.0f}",
            ),
            (
                "二、整机装配调试与试车费",
                res.final_assembly_cost,
                res.final_assembly_cost / direct * 100.0,
                f"{res.final_assembly_hours:.1f} h × ¥{res.rates.effective_assembly_rate():.0f}/h",
            ),
            (
                "三、外购件与标准件采购费",
                res.purchased_cost,
                res.purchased_cost / direct * 100.0,
                f"共 {len(res.purchased_items)} 项外购及标准件",
            ),
            (
                "直接制造成本小计（一+二+三）",
                res.direct_cost_subtotal,
                100.0,
                f"复审进度：{res.reviewed_part_count}/{res.total_part_types} 已复审 | 已调整 {res.adjusted_part_count} | 存疑 {res.flagged_part_count}",
            ),
            (
                f"四、制造管理费 ({res.rates.overhead_pct:.1f}%) + 利润 ({res.rates.profit_pct:.1f}%)",
                res.overhead_cost + res.profit_cost,
                (res.overhead_cost + res.profit_cost) / direct * 100.0,
                f"管理费 ¥{res.overhead_cost:,.2f} + 利润 ¥{res.profit_cost:,.2f}",
            ),
            (
                "五、未税报价合计",
                res.subtotal_excl_vat,
                None,
                f"增值税 ({res.rates.vat_pct:.1f}%)：¥{res.vat_cost:,.2f}",
            ),
            (
                f"{final_lbl}（{res.rates.batch_sets} 台/套）",
                res.grand_total_quote,
                None,
                f"单台折合报价：¥{res.unit_machine_quote:,.2f}/台 | 原表参考(Z25-20)自制：¥{res.orig_bom_reported_total:,.2f}",
            ),
        ]
        self.summary_table.setRowCount(len(rows))
        for r, (label, amt, pct, note) in enumerate(rows):
            it_lbl = QTableWidgetItem(label)
            it_amt = QTableWidgetItem(f"¥{amt:,.2f}")
            it_amt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            it_pct = QTableWidgetItem(f"{pct:.1f}%" if pct is not None else "-")
            it_pct.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            it_note = QTableWidgetItem(note)
            if r in (3, 6):
                font = it_lbl.font()
                font.setBold(True)
                for it in (it_lbl, it_amt, it_pct, it_note):
                    it.setFont(font)
            self.summary_table.setItem(r, 0, it_lbl)
            self.summary_table.setItem(r, 1, it_amt)
            self.summary_table.setItem(r, 2, it_pct)
            self.summary_table.setItem(r, 3, it_note)

    # ------------------------------------------------------------------
    # Sub-tab 1: Equipment Table & Preview Card Helpers
    # ------------------------------------------------------------------
    def _current_equip_choices(self) -> List[Tuple[str, str, str]]:
        """Return (code, name, workcenter) tuples currently listed in equip_table."""
        choices: List[Tuple[str, str, str]] = []
        for r in range(self.equip_table.rowCount()):
            code_it = self.equip_table.item(r, 1)
            name_it = self.equip_table.item(r, 2)
            wc_w = self.equip_table.cellWidget(r, 3)
            code = code_it.text().strip() if code_it else ""
            name = name_it.text().strip() if name_it else ""
            wc = wc_w.currentText().strip() if isinstance(wc_w, QComboBox) else "铣削/CNC"
            if code:
                choices.append((code, name or code, wc))
        return choices

    def _apply_equip_thumb_item(self, item: QTableWidgetItem, image_path: str) -> None:
        clean_path = str(image_path or "").strip()
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setData(Qt.ItemDataRole.UserRole, clean_path)
        preview_eq = EquipmentPreset(
            code="PREVIEW",
            name="PREVIEW",
            workcenter=WORKCENTER_ORDER[0],
            hourly_rate=0.0,
            image_path=clean_path,
        )
        icon = load_equipment_icon(preview_eq, 68, 50)
        if not icon.isNull():
            item.setIcon(icon)
            item.setText("")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setToolTip(clean_path)
        else:
            item.setIcon(QIcon())
            item.setText("无图")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setForeground(QColor(self._palette.text_muted))
            item.setToolTip("暂无设备图片（可在右侧卡片上传实拍图）")

    def _read_equip_row_snapshot(self, row: int) -> Optional[Tuple[str, str, str, float, str, str]]:
        if not (0 <= row < self.equip_table.rowCount()):
            return None
        img_it = self.equip_table.item(row, 0)
        code_it = self.equip_table.item(row, 1)
        name_it = self.equip_table.item(row, 2)
        wc_w = self.equip_table.cellWidget(row, 3)
        rate_w = self.equip_table.cellWidget(row, 4)
        note_it = self.equip_table.item(row, 5)

        raw_img = img_it.data(Qt.ItemDataRole.UserRole) if img_it else ""
        image_path = str(raw_img).strip() if raw_img is not None else ""
        code = code_it.text().strip() if code_it else ""
        name = name_it.text().strip() if name_it else ""
        wc = wc_w.currentText().strip() if isinstance(wc_w, QComboBox) else WORKCENTER_ORDER[0]
        rate = rate_w.value() if isinstance(rate_w, QDoubleSpinBox) else 0.0
        notes = note_it.text().strip() if note_it else ""
        return code, name, wc, rate, notes, image_path

    def _refresh_equip_preview_card(self) -> None:
        if not hasattr(self, "equip_preview_card"):
            return
        row = self.equip_table.currentRow()
        snap = self._read_equip_row_snapshot(row)
        if snap is None:
            self.equip_preview_img.setPixmap(QPixmap())
            self.equip_preview_img.setText("暂无设备图片")
            self.equip_preview_title.setText("未选中设备")
            self.equip_preview_badge.setText("")
            self.equip_preview_badge.setVisible(False)
            self.equip_preview_notes.setText("请在左侧设备列表中选择一台设备查看实景图与参数说明。")
            for btn in (
                self.btn_zoom_equip_img,
                self.btn_upload_equip_img,
                self.btn_reset_equip_img,
                self.btn_clear_equip_img,
            ):
                btn.setEnabled(False)
            return

        code, name, wc, rate, notes, image_path = snap
        self.equip_preview_title.setText(f"{code or '未填编码'} — {name or '未命名设备'}")
        self.equip_preview_badge.setText(f"{wc} | ¥{rate:.1f}/h")
        self.equip_preview_badge.setVisible(True)
        self.equip_preview_notes.setText(notes or "（暂无适用范围与参数说明）")

        preview_eq = EquipmentPreset(
            code=code or "PREVIEW",
            name=name or "PREVIEW",
            workcenter=wc if wc in WORKCENTER_ORDER else WORKCENTER_ORDER[0],
            hourly_rate=max(0.0, rate),
            notes=notes,
            image_path=image_path,
        )
        pix = load_equipment_pixmap(preview_eq, 286, 214)
        has_valid_img = pix is not None and not pix.isNull()
        if has_valid_img and pix is not None:
            self.equip_preview_img.setPixmap(pix)
            self.equip_preview_img.setText("")
        else:
            self.equip_preview_img.setPixmap(QPixmap())
            self.equip_preview_img.setText("暂无设备图片")

        self.btn_zoom_equip_img.setEnabled(has_valid_img)
        self.btn_upload_equip_img.setEnabled(True)
        self.btn_reset_equip_img.setEnabled(bool(default_equipment_image_relpath(code)))
        self.btn_clear_equip_img.setEnabled(bool(image_path))

    def _on_equip_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading:
            return
        if item.column() in (1, 2):
            self._sync_operation_equipment_combos()
        if item.row() == self.equip_table.currentRow() and item.column() in (1, 2, 5):
            self._refresh_equip_preview_card()

    def _on_equip_cell_double_clicked(self, row: int, col: int) -> None:
        if col == 0 and row >= 0:
            self._on_zoom_equip_img_clicked()

    def _on_zoom_equip_img_clicked(self) -> None:
        row = self.equip_table.currentRow()
        snap = self._read_equip_row_snapshot(row)
        if snap is None:
            return
        code, name, wc, rate, notes, image_path = snap
        preview_eq = EquipmentPreset(
            code=code or "PREVIEW",
            name=name or "PREVIEW",
            workcenter=wc if wc in WORKCENTER_ORDER else WORKCENTER_ORDER[0],
            hourly_rate=max(0.0, rate),
            notes=notes,
            image_path=image_path,
        )
        resolved = preview_eq.resolve_image_path()
        if resolved is None:
            QMessageBox.warning(self, "暂无图片", "当前选中设备暂无可用的设备实景图。")
            return
        dlg = EquipmentImageZoomDialog(
            f"{code} {name}".strip(),
            resolved,
            parent=self,
            palette=self._palette,
        )
        dlg.exec()

    def _preset_key_for_name(self, preset_name: str) -> str:
        name = str(preset_name or "").strip()
        if name == "车间实务工种费率":
            return "workshop"
        if name == "工厂内部平价 ¥40/h":
            return "flat40"
        if name == "一线外协高配费率":
            return "high_tier"
        return ""

    def _highlight_active_preset_btn(self, active_key: str) -> None:
        preset_map = (
            ("workshop", self.btn_workshop),
            ("flat40", self.btn_flat40),
            ("high_tier", self.btn_high_tier),
        )
        for key, btn in preset_map:
            btn.setProperty("presetActive", "true" if key == active_key else "false")
            st = btn.style()
            st.unpolish(btn)
            st.polish(btn)

    def apply_theme(self, palette: ThemePalette) -> None:
        """Apply active ThemePalette to all buttons, sub-tab SVG icons, and muted table cells."""
        self._palette = palette
        fg = palette.text_secondary
        dis = palette.text_disabled
        white = "#ffffff"
        accent_fg = palette.kpi_accent_fg

        self.btn_apply.setIcon(make_icon("check", accent_fg, disabled_color=dis, size=14))
        self.btn_save.setIcon(make_icon("save", fg, disabled_color=dis, size=14))
        self.btn_export_bundle.setIcon(make_icon("package", fg, disabled_color=dis, size=14))
        self.btn_import_bundle.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))

        for idx, icon_name in enumerate(("wrench", "layers", "sliders", "list", "chart")):
            self.sub_tabs.setTabIcon(idx, make_icon(icon_name, fg, disabled_color=dis, size=14))

        for btn in (self.btn_add_equip, self.btn_add_mat, self.btn_add_treat, self.btn_add_op):
            btn.setIcon(make_icon("plus", white, disabled_color=dis, size=14))
        for btn in (self.btn_del_equip, self.btn_del_mat, self.btn_del_treat, self.btn_del_op):
            btn.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        for btn in (self.btn_reset_equip, self.btn_reset_mat, self.btn_reset_treat, self.btn_reset_op):
            btn.setIcon(make_icon("reset", fg, disabled_color=dis, size=14))
        for btn in (self.btn_save_equip, self.btn_save_mat, self.btn_save_treat, self.btn_save_op):
            btn.setIcon(make_icon("save", fg, disabled_color=dis, size=14))
        for btn in (self.btn_import_equip, self.btn_import_mat, self.btn_import_treat, self.btn_import_op):
            btn.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))

        self.btn_zoom_equip_img.setIcon(make_icon("zoom-in", fg, disabled_color=dis, size=13))
        self.btn_upload_equip_img.setIcon(make_icon("import", fg, disabled_color=dis, size=13))
        self.btn_reset_equip_img.setIcon(make_icon("reset", fg, disabled_color=dis, size=13))
        self.btn_clear_equip_img.setIcon(make_icon("trash", fg, disabled_color=dis, size=13))

        prev = self._loading
        self._loading = True
        try:
            for r in range(self.equip_table.rowCount()):
                item = self.equip_table.item(r, 0)
                if item is not None and item.text() == "无图":
                    item.setForeground(QColor(palette.text_muted))
        finally:
            self._loading = prev

    def _on_upload_equip_img_clicked(self) -> None:
        row = self.equip_table.currentRow()
        snap = self._read_equip_row_snapshot(row)
        if snap is None:
            QMessageBox.warning(self, "未选中设备", "请先选中要更换图片的设备行。")
            return
        code = snap[0] or f"EQ-ROW-{row + 1}"
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            f"为 {code} 选择设备实拍图片",
            str(Path.home()),
            "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp)",
        )
        if not file_str:
            return
        try:
            imported_path = import_custom_equipment_image(Path(file_str), code)
        except (ValueError, OSError) as exc:
            QMessageBox.critical(self, "图片导入失败", f"无法导入所选设备图片：\n{exc}")
            return
        self.set_equipment_row_image(row, imported_path)

    def set_equipment_row_image(self, row: int, image_path: str) -> None:
        """Programmatically set a row's equipment image path and refresh its thumbnail and preview card."""
        if not (0 <= row < self.equip_table.rowCount()):
            raise IndexError(f"设备行索引越界: {row}")
        prev = self._loading
        self._loading = True
        try:
            item = self.equip_table.item(row, 0)
            if item is None:
                item = QTableWidgetItem()
                self.equip_table.setItem(row, 0, item)
            self._apply_equip_thumb_item(item, image_path)
        finally:
            self._loading = prev
        if row == self.equip_table.currentRow():
            self._refresh_equip_preview_card()

    def clear_selected_equipment_image(self) -> bool:
        """Clear the currently selected equipment row's image (preserving explicit empty state)."""
        row = self.equip_table.currentRow()
        if not (0 <= row < self.equip_table.rowCount()):
            return False
        self.set_equipment_row_image(row, "")
        return True

    def restore_selected_equipment_default_image(self) -> bool:
        """Restore the bundled default studio photo for the currently selected equipment row."""
        row = self.equip_table.currentRow()
        if not (0 <= row < self.equip_table.rowCount()):
            return False
        code_it = self.equip_table.item(row, 1)
        code = code_it.text().strip() if code_it else ""
        default_rel = default_equipment_image_relpath(code)
        self.set_equipment_row_image(row, default_rel)
        return True

    def _append_equip_table_row(self, eq: EquipmentPreset) -> int:
        row = self.equip_table.rowCount()
        self.equip_table.insertRow(row)
        self.equip_table.setRowHeight(row, 58)

        thumb_item = QTableWidgetItem()
        self._apply_equip_thumb_item(thumb_item, eq.image_path or "")
        self.equip_table.setItem(row, 0, thumb_item)
        self.equip_table.setItem(row, 1, QTableWidgetItem(eq.code))
        self.equip_table.setItem(row, 2, QTableWidgetItem(eq.name))

        wc_combo = QComboBox()
        wc_combo.addItems(list(WORKCENTER_ORDER))
        pos = wc_combo.findText(eq.workcenter)
        wc_combo.setCurrentIndex(pos if pos >= 0 else 0)
        wc_combo.currentIndexChanged.connect(
            lambda _idx: (
                self._sync_operation_equipment_combos(),
                self._refresh_equip_preview_card(),
            )
            if not self._loading
            else None
        )
        self.equip_table.setCellWidget(row, 3, wc_combo)

        rate_sp = QDoubleSpinBox()
        rate_sp.setRange(0.0, 5000.0)
        rate_sp.setDecimals(1)
        rate_sp.setSingleStep(5.0)
        rate_sp.setKeyboardTracking(False)
        _configure_table_spinbox(rate_sp)
        rate_sp.setValue(eq.hourly_rate)
        rate_sp.valueChanged.connect(
            lambda _val: self._refresh_equip_preview_card() if not self._loading else None
        )
        self.equip_table.setCellWidget(row, 4, rate_sp)

        self.equip_table.setItem(row, 5, QTableWidgetItem(eq.notes))
        return row

    def _populate_equip_table(self, catalog: List[EquipmentPreset]) -> None:
        prev = self._loading
        self._loading = True
        self.equip_table.setUpdatesEnabled(False)
        try:
            self.equip_table.setRowCount(0)
            for eq in catalog:
                self._append_equip_table_row(eq)
            if self.equip_table.rowCount() > 0:
                self.equip_table.selectRow(0)
        finally:
            self.equip_table.setUpdatesEnabled(True)
            self._loading = prev
        self._sync_operation_equipment_combos()
        self._refresh_equip_preview_card()

    def add_equipment_row(self) -> int:
        self.ensure_tables_populated()
        existing_codes = {
            (self.equip_table.item(r, 1).text().strip() if self.equip_table.item(r, 1) else "")
            for r in range(self.equip_table.rowCount())
        }
        idx = 1
        while f"EQ-CUSTOM-{idx:02d}" in existing_codes:
            idx += 1
        new_eq = EquipmentPreset(
            code=f"EQ-CUSTOM-{idx:02d}",
            name="新增设备",
            workcenter="铣削/CNC",
            hourly_rate=60.0,
            notes="自定义预置设备参数",
            image_path="",
        )
        row = self._append_equip_table_row(new_eq)
        self.equip_table.selectRow(row)
        self._sync_operation_equipment_combos()
        self._refresh_equip_preview_card()
        return row

    def delete_selected_equipment_row(self) -> bool:
        self.ensure_tables_populated()
        if self.equip_table.rowCount() <= 1:
            QMessageBox.warning(self, "无法删除", "预置设备库至少需要保留 1 台设备。")
            return False
        row = self.equip_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "未选中设备", "请先选中要删除的设备行。")
            return False
        self.equip_table.removeRow(row)
        self._sync_operation_equipment_combos()
        self._refresh_equip_preview_card()
        return True

    def reset_default_equipment_catalog(self) -> None:
        self.ensure_tables_populated()
        defaults = ShopRatesConfig.workshop_standard_rates().equipment_catalog
        self._populate_equip_table(defaults)
        self.emit_current_rates()

    # ------------------------------------------------------------------
    # Sub-tab 2: Material & Base Machining Card Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _empty_mat_meta() -> Dict[str, str]:
        return {
            "default_pre_process": "",
            "default_heat_treatment": "",
            "default_surface_finish": "",
            "base_machining_notes": "",
            "notes": "",
        }

    def _read_mat_row_meta(self, row: int) -> Dict[str, str]:
        meta = self._empty_mat_meta()
        code_it = self.mat_table.item(row, 0)
        raw = code_it.data(Qt.ItemDataRole.UserRole) if code_it is not None else None
        if isinstance(raw, dict):
            for k in meta:
                meta[k] = str(raw.get(k) or "").strip()
        return meta

    def _current_treat_codes(self, target_kind: str) -> List[Tuple[str, str]]:
        """Return (code, name) tuples currently in treat_table matching target_kind."""
        if not hasattr(self, "treat_table"):
            return []
        items: List[Tuple[str, str]] = []
        for r in range(self.treat_table.rowCount()):
            code_it = self.treat_table.item(r, 0)
            name_it = self.treat_table.item(r, 1)
            kind_w = self.treat_table.cellWidget(r, 2)
            code = code_it.text().strip() if code_it else ""
            name = name_it.text().strip() if name_it else ""
            kind = str(kind_w.currentData() or "") if isinstance(kind_w, QComboBox) else ""
            if code and kind == target_kind:
                items.append((code, name or code))
        return items

    @staticmethod
    def _read_treat_combo_value(combo: QComboBox) -> str:
        txt = combo.currentText().strip()
        if not txt or txt == "按图纸/无默认":
            return ""
        idx = combo.currentIndex()
        if idx >= 0 and combo.itemText(idx).strip() == txt:
            return str(combo.currentData() or "").strip()
        return txt

    @staticmethod
    def _set_treat_combo_value(combo: QComboBox, value: str) -> None:
        clean = str(value or "").strip()
        if not clean:
            combo.setCurrentIndex(0)
            return
        pos = combo.findData(clean)
        if pos >= 0:
            combo.setCurrentIndex(pos)
            return
        combo.setCurrentIndex(-1)
        combo.setEditText(clean)

    def _refresh_mat_treatment_combos(self) -> None:
        if not hasattr(self, "mat_default_ht_combo") or not hasattr(self, "mat_default_sf_combo"):
            return
        prev_sync = self._syncing_mat_card
        self._syncing_mat_card = True
        try:
            for combo, kind in (
                (self.mat_default_ht_combo, "heat_treat"),
                (self.mat_default_sf_combo, "surface_treat"),
            ):
                cur_val = self._read_treat_combo_value(combo)
                combo.blockSignals(True)
                try:
                    combo.clear()
                    combo.addItem("按图纸/无默认", "")
                    for code, name in self._current_treat_codes(kind):
                        combo.addItem(f"{code} | {name}", code)
                    self._set_treat_combo_value(combo, cur_val)
                finally:
                    combo.blockSignals(False)
        finally:
            self._syncing_mat_card = prev_sync

    def _update_mat_card_badge(self, row: int) -> None:
        if not hasattr(self, "mat_card_badge"):
            return
        if not (0 <= row < self.mat_table.rowCount()):
            self.mat_card_badge.setText("")
            self.mat_card_badge.setVisible(False)
            return
        code_it = self.mat_table.item(row, 0)
        factor_w = self.mat_table.cellWidget(row, 7)
        code = code_it.text().strip() if code_it else "未填编码"
        factor = factor_w.value() if isinstance(factor_w, QDoubleSpinBox) else 1.0
        self.mat_card_badge.setText(f"{code or '未填编码'} | 工时系数 ×{factor:.2f}")
        self.mat_card_badge.setVisible(True)

    def _set_mat_card_enabled(self, enabled: bool) -> None:
        for w in (
            self.mat_blank_form_edit,
            self.mat_pre_process_edit,
            self.mat_default_ht_combo,
            self.mat_default_sf_combo,
            self.mat_machining_notes_edit,
            self.mat_notes_edit,
        ):
            w.setEnabled(enabled)

    def _flush_mat_card_to_row(self, row: int) -> None:
        if not hasattr(self, "mat_machining_card"):
            return
        if not (0 <= row < self.mat_table.rowCount()):
            return
        if self._mat_card_loaded_row != row:
            return
        prev_sync = self._syncing_mat_card
        self._syncing_mat_card = True
        try:
            blank_item = self.mat_table.item(row, 8)
            blank_text = self.mat_blank_form_edit.text().strip()
            if blank_item is None:
                blank_item = QTableWidgetItem(blank_text)
                self.mat_table.setItem(row, 8, blank_item)
            elif blank_item.text() != blank_text:
                blank_item.setText(blank_text)

            code_it = self.mat_table.item(row, 0)
            if code_it is not None:
                meta = self._read_mat_row_meta(row)
                meta["default_pre_process"] = self.mat_pre_process_edit.text().strip()
                meta["default_heat_treatment"] = self._read_treat_combo_value(
                    self.mat_default_ht_combo
                )
                meta["default_surface_finish"] = self._read_treat_combo_value(
                    self.mat_default_sf_combo
                )
                meta["base_machining_notes"] = self.mat_machining_notes_edit.toPlainText().strip()
                meta["notes"] = self.mat_notes_edit.text().strip()
                code_it.setData(Qt.ItemDataRole.UserRole, meta)
        finally:
            self._syncing_mat_card = prev_sync

    def _refresh_mat_machining_card(self) -> None:
        if not hasattr(self, "mat_machining_card"):
            return
        row = self.mat_table.currentRow()
        prev_sync = self._syncing_mat_card
        self._syncing_mat_card = True
        try:
            if not (0 <= row < self.mat_table.rowCount()):
                self._mat_card_loaded_row = -1
                self.mat_card_badge.setText("")
                self.mat_card_badge.setVisible(False)
                self.mat_blank_form_edit.setText("")
                self.mat_pre_process_edit.setText("")
                self._set_treat_combo_value(self.mat_default_ht_combo, "")
                self._set_treat_combo_value(self.mat_default_sf_combo, "")
                self.mat_machining_notes_edit.setPlainText("")
                self.mat_notes_edit.setText("")
                self._set_mat_card_enabled(False)
                return

            meta = self._read_mat_row_meta(row)
            blank_it = self.mat_table.item(row, 8)
            self._mat_card_loaded_row = row
            self._set_mat_card_enabled(True)
            self._update_mat_card_badge(row)
            self.mat_blank_form_edit.setText(blank_it.text() if blank_it else "")
            self.mat_pre_process_edit.setText(meta["default_pre_process"])
            self._set_treat_combo_value(self.mat_default_ht_combo, meta["default_heat_treatment"])
            self._set_treat_combo_value(self.mat_default_sf_combo, meta["default_surface_finish"])
            self.mat_machining_notes_edit.setPlainText(meta["base_machining_notes"])
            self.mat_notes_edit.setText(meta["notes"])
        finally:
            self._syncing_mat_card = prev_sync

    def _on_mat_card_edited(self) -> None:
        if self._syncing_mat_card or self._loading:
            return
        row = self.mat_table.currentRow()
        self._flush_mat_card_to_row(row)

    def _on_mat_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._syncing_mat_card or self._loading:
            return
        if item.row() != self.mat_table.currentRow():
            return
        if item.column() == 0:
            self._update_mat_card_badge(item.row())
        elif item.column() == 8 and hasattr(self, "mat_blank_form_edit"):
            prev_sync = self._syncing_mat_card
            self._syncing_mat_card = True
            try:
                self.mat_blank_form_edit.setText(item.text())
            finally:
                self._syncing_mat_card = prev_sync

    def _on_mat_factor_changed(self, _value: float) -> None:
        if self._loading or self._syncing_mat_card:
            return
        src = self.sender()
        if src is None:
            return
        owner_row = -1
        for r in range(self.mat_table.rowCount()):
            if self.mat_table.cellWidget(r, 7) is src:
                owner_row = r
                break
        if owner_row < 0:
            return
        if owner_row == self.mat_table.currentRow():
            self._update_mat_card_badge(owner_row)

    def _append_material_table_row(self, mat: MaterialPreset) -> int:
        row = self.mat_table.rowCount()
        self.mat_table.insertRow(row)
        code_item = QTableWidgetItem(mat.code)
        code_item.setData(
            Qt.ItemDataRole.UserRole,
            {
                "default_pre_process": mat.default_pre_process,
                "default_heat_treatment": mat.default_heat_treatment,
                "default_surface_finish": mat.default_surface_finish,
                "base_machining_notes": mat.base_machining_notes,
                "notes": mat.notes,
            },
        )
        self.mat_table.setItem(row, 0, code_item)
        self.mat_table.setItem(row, 1, QTableWidgetItem(mat.name))

        cat_combo = QComboBox()
        cat_combo.addItems(list(MATERIAL_CATEGORY_ORDER))
        pos = cat_combo.findText(mat.category)
        cat_combo.setCurrentIndex(pos if pos >= 0 else 0)
        self.mat_table.setCellWidget(row, 2, cat_combo)

        self.mat_table.setItem(row, 3, QTableWidgetItem(mat.keywords))

        dens_sp = QDoubleSpinBox()
        dens_sp.setRange(0.1, 25.0)
        dens_sp.setDecimals(2)
        dens_sp.setSingleStep(0.05)
        dens_sp.setKeyboardTracking(False)
        _configure_table_spinbox(dens_sp)
        dens_sp.setMinimumWidth(62)
        dens_sp.setValue(mat.density_g_cm3)
        self.mat_table.setCellWidget(row, 4, dens_sp)

        price_sp = QDoubleSpinBox()
        price_sp.setRange(0.0, 5000.0)
        price_sp.setDecimals(2)
        price_sp.setSingleStep(0.5)
        price_sp.setKeyboardTracking(False)
        _configure_table_spinbox(price_sp)
        price_sp.setMinimumWidth(62)
        price_sp.setValue(mat.price_per_kg)
        self.mat_table.setCellWidget(row, 5, price_sp)

        ratio_sp = QDoubleSpinBox()
        ratio_sp.setRange(1.0, 3.0)
        ratio_sp.setDecimals(2)
        ratio_sp.setSingleStep(0.05)
        ratio_sp.setKeyboardTracking(False)
        _configure_table_spinbox(ratio_sp)
        ratio_sp.setMinimumWidth(62)
        ratio_sp.setValue(mat.blank_ratio)
        self.mat_table.setCellWidget(row, 6, ratio_sp)

        factor_sp = QDoubleSpinBox()
        factor_sp.setRange(0.30, 3.00)
        factor_sp.setDecimals(2)
        factor_sp.setSingleStep(0.05)
        factor_sp.setKeyboardTracking(False)
        _configure_table_spinbox(factor_sp)
        factor_sp.setMinimumWidth(62)
        factor_sp.setValue(mat.machinability_factor)
        factor_sp.valueChanged.connect(self._on_mat_factor_changed)
        self.mat_table.setCellWidget(row, 7, factor_sp)

        self.mat_table.setItem(row, 8, QTableWidgetItem(mat.default_blank_form))
        return row

    def _populate_material_table(self, catalog: List[MaterialPreset]) -> None:
        prev = self._loading
        self._loading = True
        self.mat_table.setUpdatesEnabled(False)
        try:
            self._mat_card_loaded_row = -1
            self.mat_table.setRowCount(0)
            for mat in catalog:
                self._append_material_table_row(mat)
            if self.mat_table.rowCount() > 0:
                self.mat_table.selectRow(0)
        finally:
            self.mat_table.setUpdatesEnabled(True)
            self._loading = prev
        self._refresh_mat_treatment_combos()
        self._refresh_mat_machining_card()

    def add_material_row(self) -> int:
        self.ensure_tables_populated()
        existing_codes = {
            (self.mat_table.item(r, 0).text().strip() if self.mat_table.item(r, 0) else "")
            for r in range(self.mat_table.rowCount())
        }
        idx = 1
        while f"MAT-CUSTOM-{idx:02d}" in existing_codes:
            idx += 1
        new_mat = MaterialPreset(
            code=f"MAT-CUSTOM-{idx:02d}",
            name="新增材料",
            category="钢件",
            keywords=f"MAT-CUSTOM-{idx:02d}",
            density_g_cm3=7.85,
            price_per_kg=8.0,
            blank_ratio=1.18,
            machinability_factor=1.00,
            default_blank_form="钢板/圆钢下料",
            default_pre_process="带锯定尺下料",
            base_machining_notes="",
            notes="自定义材料参数",
        )
        row = self._append_material_table_row(new_mat)
        self.mat_table.selectRow(row)
        self._refresh_mat_machining_card()
        return row

    def delete_selected_material_row(self) -> bool:
        self.ensure_tables_populated()
        if self.mat_table.rowCount() <= 1:
            QMessageBox.warning(self, "无法删除", "材料与基础加工库至少需要保留 1 种材料。")
            return False
        row = self.mat_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "未选中材料", "请先选中要删除的材料行。")
            return False
        self._mat_card_loaded_row = -1
        self.mat_table.removeRow(row)
        if self.mat_table.rowCount() > 0:
            self.mat_table.selectRow(min(row, self.mat_table.rowCount() - 1))
        self._refresh_mat_machining_card()
        return True

    def reset_default_material_catalog(self) -> None:
        self.ensure_tables_populated()
        defaults = ShopRatesConfig.workshop_standard_rates().material_catalog
        self._populate_material_table(defaults)
        self.emit_current_rates()

    # ------------------------------------------------------------------
    # Sub-tab 3: Treatment Table Helpers
    # ------------------------------------------------------------------
    def _append_treatment_table_row(self, tr: TreatmentPreset) -> int:
        row = self.treat_table.rowCount()
        self.treat_table.insertRow(row)
        self.treat_table.setItem(row, 0, QTableWidgetItem(tr.code))
        self.treat_table.setItem(row, 1, QTableWidgetItem(tr.name))

        kind_combo = QComboBox()
        for label, val in _TREAT_KIND_OPTIONS:
            kind_combo.addItem(label, val)
        pos = kind_combo.findData(tr.kind)
        kind_combo.setCurrentIndex(pos if pos >= 0 else 0)
        kind_combo.currentIndexChanged.connect(
            lambda _idx: self._refresh_mat_treatment_combos() if not self._loading else None
        )
        self.treat_table.setCellWidget(row, 2, kind_combo)

        self.treat_table.setItem(row, 3, QTableWidgetItem(tr.keywords))

        price_sp = QDoubleSpinBox()
        price_sp.setRange(0.0, 500.0)
        price_sp.setDecimals(2)
        price_sp.setSingleStep(0.5)
        price_sp.setKeyboardTracking(False)
        _configure_table_spinbox(price_sp)
        price_sp.setValue(tr.price_per_kg)
        self.treat_table.setCellWidget(row, 4, price_sp)

        min_sp = QDoubleSpinBox()
        min_sp.setRange(0.0, 50000.0)
        min_sp.setDecimals(1)
        min_sp.setSingleStep(10.0)
        min_sp.setKeyboardTracking(False)
        _configure_table_spinbox(min_sp)
        min_sp.setValue(tr.batch_min_rmb)
        self.treat_table.setCellWidget(row, 5, min_sp)

        lead_sp = QDoubleSpinBox()
        lead_sp.setRange(0.0, 60.0)
        lead_sp.setDecimals(1)
        lead_sp.setSingleStep(0.5)
        lead_sp.setKeyboardTracking(False)
        _configure_table_spinbox(lead_sp)
        lead_sp.setValue(tr.lead_days)
        self.treat_table.setCellWidget(row, 6, lead_sp)

        self.treat_table.setItem(row, 7, QTableWidgetItem(tr.notes))
        return row

    def _on_treat_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading:
            return
        if item.column() in (0, 1):
            self._refresh_mat_treatment_combos()

    def _populate_treatment_table(self, catalog: List[TreatmentPreset]) -> None:
        prev = self._loading
        self._loading = True
        self.treat_table.setUpdatesEnabled(False)
        try:
            self.treat_table.setRowCount(0)
            for tr in catalog:
                self._append_treatment_table_row(tr)
        finally:
            self.treat_table.setUpdatesEnabled(True)
            self._loading = prev
        self._refresh_mat_treatment_combos()

    def add_treatment_row(self) -> int:
        self.ensure_tables_populated()
        existing_codes = {
            (self.treat_table.item(r, 0).text().strip() if self.treat_table.item(r, 0) else "")
            for r in range(self.treat_table.rowCount())
        }
        idx = 1
        while f"TR-CUSTOM-{idx:02d}" in existing_codes:
            idx += 1
        new_tr = TreatmentPreset(
            code=f"TR-CUSTOM-{idx:02d}",
            name="新增外协处理工艺",
            kind="surface_treat",
            keywords=f"TR-CUSTOM-{idx:02d}",
            price_per_kg=4.0,
            batch_min_rmb=100.0,
            lead_days=2.0,
            notes="自定义热处理/表面处理参数",
        )
        prev = self._loading
        self._loading = True
        try:
            row = self._append_treatment_table_row(new_tr)
            self.treat_table.selectRow(row)
        finally:
            self._loading = prev
        self._refresh_mat_treatment_combos()
        return row

    def delete_selected_treatment_row(self) -> bool:
        self.ensure_tables_populated()
        if self.treat_table.rowCount() <= 1:
            QMessageBox.warning(self, "无法删除", "热处理与表面处理库至少需要保留 1 项工艺。")
            return False
        row = self.treat_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "未选中工艺", "请先选中要删除的工艺行。")
            return False
        self.treat_table.removeRow(row)
        self._refresh_mat_treatment_combos()
        return True

    def reset_default_treatment_catalog(self) -> None:
        self.ensure_tables_populated()
        defaults = ShopRatesConfig.workshop_standard_rates().treatment_catalog
        self._populate_treatment_table(defaults)
        self.emit_current_rates()

    # ------------------------------------------------------------------
    # Sub-tab 4: Operation Presets Table Helpers
    # ------------------------------------------------------------------
    def _populate_op_equip_combo(
        self,
        combo: QComboBox,
        selected_code: Optional[str],
        choices: List[Tuple[str, str, str]],
    ) -> None:
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem("（按工种默认）", "")
            for code, name, _wc in choices:
                combo.addItem(f"{code} | {name}", code)
            target = (selected_code or "").strip()
            pos = combo.findData(target)
            combo.setCurrentIndex(pos if pos >= 0 else 0)
        finally:
            combo.blockSignals(False)

    def _sync_operation_equipment_combos(self) -> None:
        if not hasattr(self, "op_table"):
            return
        choices = self._current_equip_choices()
        for r in range(self.op_table.rowCount()):
            eq_w = self.op_table.cellWidget(r, 4)
            if isinstance(eq_w, QComboBox):
                cur_code = str(eq_w.currentData() or "")
                self._populate_op_equip_combo(eq_w, cur_code, choices)

    def _apply_op_row_state(
        self,
        type_combo: QComboBox,
        wc_combo: QComboBox,
        eq_combo: QComboBox,
        setup_sp: QDoubleSpinBox,
        run_sp: QDoubleSpinBox,
        *,
        source: str,
    ) -> None:
        if self._syncing_op_row:
            return
        self._syncing_op_row = True
        try:
            if source == "wc":
                wc_txt = wc_combo.currentText()
                if wc_txt == "外协热处理":
                    type_combo.setCurrentIndex(type_combo.findData("subcontract_ht"))
                elif wc_txt == "外协表面处理":
                    type_combo.setCurrentIndex(type_combo.findData("subcontract_sf"))
                else:
                    if str(type_combo.currentData() or "inhouse") != "inhouse":
                        type_combo.setCurrentIndex(type_combo.findData("inhouse"))
                    eq_code = str(eq_combo.currentData() or "")
                    if eq_code and wc_txt in WORKCENTER_ORDER:
                        choices = self._current_equip_choices()
                        cur_eq_wc = next(
                            (wc for code, _name, wc in choices if code == eq_code), None
                        )
                        if cur_eq_wc != wc_txt:
                            matching_code = next(
                                (code for code, _name, wc in choices if wc == wc_txt), ""
                            )
                            pos_eq = eq_combo.findData(matching_code)
                            eq_combo.setCurrentIndex(pos_eq if pos_eq >= 0 else 0)
            elif source == "eq":
                eq_code = str(eq_combo.currentData() or "")
                if eq_code:
                    for code, _name, wc in self._current_equip_choices():
                        if code == eq_code:
                            pos = wc_combo.findText(wc)
                            if pos >= 0:
                                wc_combo.setCurrentIndex(pos)
                            break

            step_type = str(type_combo.currentData() or "inhouse")
            is_inhouse = step_type == "inhouse"
            if step_type == "subcontract_ht":
                wc_combo.setCurrentIndex(wc_combo.findText("外协热处理"))
                eq_combo.setCurrentIndex(0)
                setup_sp.setValue(0.0)
                run_sp.setValue(0.0)
            elif step_type == "subcontract_sf":
                wc_combo.setCurrentIndex(wc_combo.findText("外协表面处理"))
                eq_combo.setCurrentIndex(0)
                setup_sp.setValue(0.0)
                run_sp.setValue(0.0)
            elif wc_combo.currentText() not in WORKCENTER_ORDER:
                wc_combo.setCurrentIndex(wc_combo.findText("铣削/CNC"))

            eq_combo.setEnabled(is_inhouse)
            setup_sp.setEnabled(is_inhouse)
            run_sp.setEnabled(is_inhouse)
        finally:
            self._syncing_op_row = False

    def _append_operation_table_row(self, op: OperationPreset) -> int:
        row = self.op_table.rowCount()
        self.op_table.insertRow(row)
        self.op_table.setItem(row, 0, QTableWidgetItem(op.code))
        self.op_table.setItem(row, 1, QTableWidgetItem(op.name))

        type_combo = QComboBox()
        for label, val in _STEP_TYPE_OPTIONS:
            type_combo.addItem(label, val)
        pos_t = type_combo.findData(op.step_type)
        type_combo.setCurrentIndex(pos_t if pos_t >= 0 else 0)
        self.op_table.setCellWidget(row, 2, type_combo)

        wc_combo = QComboBox()
        wc_combo.addItems(list(ALL_STEP_WORKCENTERS))
        pos_w = wc_combo.findText(op.workcenter)
        wc_combo.setCurrentIndex(pos_w if pos_w >= 0 else 0)
        self.op_table.setCellWidget(row, 3, wc_combo)

        eq_combo = QComboBox()
        self._populate_op_equip_combo(eq_combo, op.equipment_code, self._current_equip_choices())
        self.op_table.setCellWidget(row, 4, eq_combo)

        setup_sp = QDoubleSpinBox()
        setup_sp.setRange(0.0, 2000.0)
        setup_sp.setDecimals(1)
        setup_sp.setSingleStep(5.0)
        setup_sp.setKeyboardTracking(False)
        _configure_table_spinbox(setup_sp)
        setup_sp.setValue(op.default_setup_min)
        self.op_table.setCellWidget(row, 5, setup_sp)

        run_sp = QDoubleSpinBox()
        run_sp.setRange(0.0, 5000.0)
        run_sp.setDecimals(1)
        run_sp.setSingleStep(5.0)
        run_sp.setKeyboardTracking(False)
        _configure_table_spinbox(run_sp)
        run_sp.setValue(op.default_run_min)
        self.op_table.setCellWidget(row, 6, run_sp)

        self.op_table.setItem(row, 7, QTableWidgetItem(op.default_description))

        is_inhouse = op.step_type == "inhouse"
        eq_combo.setEnabled(is_inhouse)
        setup_sp.setEnabled(is_inhouse)
        run_sp.setEnabled(is_inhouse)

        type_combo.currentIndexChanged.connect(
            lambda _i, tc=type_combo, wc=wc_combo, ec=eq_combo, ss=setup_sp, rs=run_sp: self._apply_op_row_state(
                tc, wc, ec, ss, rs, source="type"
            )
        )
        wc_combo.currentIndexChanged.connect(
            lambda _i, tc=type_combo, wc=wc_combo, ec=eq_combo, ss=setup_sp, rs=run_sp: self._apply_op_row_state(
                tc, wc, ec, ss, rs, source="wc"
            )
        )
        eq_combo.currentIndexChanged.connect(
            lambda _i, tc=type_combo, wc=wc_combo, ec=eq_combo, ss=setup_sp, rs=run_sp: self._apply_op_row_state(
                tc, wc, ec, ss, rs, source="eq"
            )
        )
        return row

    def _populate_operation_table(self, presets: List[OperationPreset]) -> None:
        self.op_table.setUpdatesEnabled(False)
        try:
            self.op_table.setRowCount(0)
            for op in presets:
                self._append_operation_table_row(op)
        finally:
            self.op_table.setUpdatesEnabled(True)

    def add_operation_row(self) -> int:
        self.ensure_tables_populated()
        existing_codes = {
            (self.op_table.item(r, 0).text().strip() if self.op_table.item(r, 0) else "")
            for r in range(self.op_table.rowCount())
        }
        idx = 1
        while f"OP-CUSTOM-{idx:02d}" in existing_codes:
            idx += 1
        choices = self._current_equip_choices()
        default_eq = "EQ-VMC850" if any(c[0] == "EQ-VMC850" for c in choices) else (choices[0][0] if choices else None)
        default_wc = next((c[2] for c in choices if c[0] == default_eq), "铣削/CNC")
        new_op = OperationPreset(
            code=f"OP-CUSTOM-{idx:02d}",
            name="新增标准工序",
            step_type="inhouse",
            workcenter=default_wc,
            equipment_code=default_eq,
            default_setup_min=15.0,
            default_run_min=20.0,
            default_description="自定义标准工序内容与检验要求",
        )
        row = self._append_operation_table_row(new_op)
        self.op_table.selectRow(row)
        return row

    def delete_selected_operation_row(self) -> bool:
        self.ensure_tables_populated()
        if self.op_table.rowCount() <= 1:
            QMessageBox.warning(self, "无法删除", "标准工序模板库至少需要保留 1 项模板。")
            return False
        row = self.op_table.currentRow()
        if row < 0:
            QMessageBox.warning(self, "未选中模板", "请先选中要删除的标准工序模板行。")
            return False
        self.op_table.removeRow(row)
        return True

    def reset_default_operation_presets(self) -> None:
        self.ensure_tables_populated()
        defaults = ShopRatesConfig.workshop_standard_rates().operation_presets
        self._populate_operation_table(defaults)
        self.emit_current_rates()

    # ------------------------------------------------------------------
    # Load & Collect All 5 Preset Domains
    # ------------------------------------------------------------------
    def load_rates(self, cfg: ShopRatesConfig, *, defer_tables: bool = False) -> None:
        if defer_tables and not self._tables_populated:
            cfg_copy = cfg.model_copy(deep=True)
            cfg_copy.sync_catalogs()
            self._pending_rates = cfg_copy
            self._current_preset_name = cfg_copy.preset_name
            self.preset_label.setText(f"当前方案：{cfg_copy.preset_name}")
            self._highlight_active_preset_btn(self._preset_key_for_name(cfg_copy.preset_name))
            return

        self._loading = True
        try:
            cfg.sync_catalogs()
            self._current_preset_name = cfg.preset_name
            self.preset_label.setText(f"当前方案：{cfg.preset_name}")
            self._highlight_active_preset_btn(self._preset_key_for_name(cfg.preset_name))

            self._populate_equip_table(cfg.equipment_catalog)
            self._populate_treatment_table(cfg.treatment_catalog)
            self._populate_material_table(cfg.material_catalog)
            self._populate_operation_table(cfg.operation_presets)

            self.ht_min_spin.setValue(cfg.heat_treat_batch_min_rmb)
            self.sf_min_spin.setValue(cfg.surface_treat_batch_min_rmb)
            self.proc_lead_spin.setValue(cfg.material_procurement_lead_days)
            self.ht_lead_spin.setValue(cfg.external_heat_treat_lead_days)
            self.sf_lead_spin.setValue(cfg.external_surface_treat_lead_days)

            self.batch_sets_spin.setValue(cfg.batch_sets)
            self.overhead_spin.setValue(cfg.overhead_pct)
            self.profit_spin.setValue(cfg.profit_pct)
            self.vat_spin.setValue(cfg.vat_pct)
            self.include_vat_chk.setChecked(cfg.include_vat)
            self.final_asm_spin.setValue(cfg.final_assembly_hours_per_set)

            self.wc_table.setUpdatesEnabled(False)
            try:
                for row, wc_name in enumerate(WORKCENTER_ORDER):
                    wc = cfg.get_workcenter(wc_name)
                    name_item = QTableWidgetItem(wc_name)
                    name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.wc_table.setItem(row, 0, name_item)

                    rate_sp = QDoubleSpinBox()
                    rate_sp.setRange(0.0, 2000.0)
                    rate_sp.setDecimals(1)
                    rate_sp.setKeyboardTracking(False)
                    _configure_table_spinbox(rate_sp)
                    rate_sp.setValue(wc.hourly_rate)
                    self.wc_table.setCellWidget(row, 1, rate_sp)

                    cnt_sp = QSpinBox()
                    cnt_sp.setRange(1, 50)
                    cnt_sp.setKeyboardTracking(False)
                    _configure_table_spinbox(cnt_sp)
                    cnt_sp.setValue(wc.machine_count)
                    self.wc_table.setCellWidget(row, 2, cnt_sp)

                    hrs_sp = QDoubleSpinBox()
                    hrs_sp.setRange(1.0, 24.0)
                    hrs_sp.setDecimals(1)
                    hrs_sp.setKeyboardTracking(False)
                    _configure_table_spinbox(hrs_sp)
                    hrs_sp.setValue(wc.daily_hours)
                    self.wc_table.setCellWidget(row, 3, hrs_sp)

                    eff_sp = QDoubleSpinBox()
                    eff_sp.setRange(0.1, 1.0)
                    eff_sp.setSingleStep(0.05)
                    eff_sp.setDecimals(2)
                    eff_sp.setKeyboardTracking(False)
                    _configure_table_spinbox(eff_sp)
                    eff_sp.setValue(wc.efficiency)
                    self.wc_table.setCellWidget(row, 4, eff_sp)

                    self.wc_table.setItem(row, 5, QTableWidgetItem(wc.equipment_label))
            finally:
                self.wc_table.setUpdatesEnabled(True)
            self._tables_populated = True
            self._pending_rates = None
        finally:
            self._loading = False

    def collect_equipment_catalog(self) -> List[EquipmentPreset]:
        if self.equip_table.rowCount() == 0:
            raise ValueError("预置设备库不能为空，至少需保留 1 台设备。")
        equips: List[EquipmentPreset] = []
        seen: set[str] = set()
        for row in range(self.equip_table.rowCount()):
            img_item = self.equip_table.item(row, 0)
            code_item = self.equip_table.item(row, 1)
            name_item = self.equip_table.item(row, 2)
            wc_w = self.equip_table.cellWidget(row, 3)
            rate_w = self.equip_table.cellWidget(row, 4)
            note_item = self.equip_table.item(row, 5)

            raw_img = img_item.data(Qt.ItemDataRole.UserRole) if img_item else ""
            image_path = str(raw_img).strip() if raw_img is not None else ""
            code = code_item.text().strip() if code_item else ""
            name = name_item.text().strip() if name_item else ""
            wc = wc_w.currentText().strip() if isinstance(wc_w, QComboBox) else "铣削/CNC"
            if isinstance(rate_w, QDoubleSpinBox):
                rate_w.interpretText()
                rate_val = rate_w.value()
            else:
                rate_val = 50.0
            notes = note_item.text().strip() if note_item else ""

            if not code:
                raise ValueError(f"预置设备库第 {row + 1} 行「设备编码」不能为空。")
            if not name:
                raise ValueError(f"预置设备库第 {row + 1} 行「设备名称」不能为空。")
            if code in seen:
                raise ValueError(f"预置设备库存在重复设备编码：{code}（第 {row + 1} 行）")
            seen.add(code)
            equips.append(
                EquipmentPreset(
                    code=code,
                    name=name,
                    workcenter=wc,
                    hourly_rate=round(rate_val, 2),
                    notes=notes,
                    image_path=image_path,
                )
            )
        return equips

    def collect_material_catalog(self) -> List[MaterialPreset]:
        if self.mat_table.rowCount() == 0:
            raise ValueError("材料与基础加工库不能为空，至少需保留 1 种材料。")
        if 0 <= self.mat_table.currentRow() < self.mat_table.rowCount():
            self._flush_mat_card_to_row(self.mat_table.currentRow())
        materials: List[MaterialPreset] = []
        seen: set[str] = set()
        for row in range(self.mat_table.rowCount()):
            code_it = self.mat_table.item(row, 0)
            name_it = self.mat_table.item(row, 1)
            cat_w = self.mat_table.cellWidget(row, 2)
            kw_it = self.mat_table.item(row, 3)
            dens_w = self.mat_table.cellWidget(row, 4)
            price_w = self.mat_table.cellWidget(row, 5)
            ratio_w = self.mat_table.cellWidget(row, 6)
            factor_w = self.mat_table.cellWidget(row, 7)
            blank_it = self.mat_table.item(row, 8)

            code = code_it.text().strip() if code_it else ""
            name = name_it.text().strip() if name_it else ""
            category = cat_w.currentText().strip() if isinstance(cat_w, QComboBox) else "钢件"
            keywords = kw_it.text().strip() if kw_it else ""
            if isinstance(dens_w, QDoubleSpinBox):
                dens_w.interpretText()
                density = dens_w.value()
            else:
                density = 7.85
            if isinstance(price_w, QDoubleSpinBox):
                price_w.interpretText()
                price = price_w.value()
            else:
                price = 5.5
            if isinstance(ratio_w, QDoubleSpinBox):
                ratio_w.interpretText()
                ratio = ratio_w.value()
            else:
                ratio = 1.18
            if isinstance(factor_w, QDoubleSpinBox):
                factor_w.interpretText()
                machinability_factor = factor_w.value()
            else:
                machinability_factor = 1.0
            default_blank_form = blank_it.text().strip() if blank_it else ""
            meta = self._read_mat_row_meta(row)

            if not code:
                raise ValueError(f"材料库第 {row + 1} 行「材料编码」不能为空。")
            if not name:
                raise ValueError(f"材料库第 {row + 1} 行「材料名称」不能为空。")
            if code in seen:
                raise ValueError(f"材料库存在重复材料编码：{code}（第 {row + 1} 行）")
            seen.add(code)
            materials.append(
                MaterialPreset(
                    code=code,
                    name=name,
                    category=category,  # type: ignore[arg-type]
                    keywords=keywords,
                    density_g_cm3=round(density, 3),
                    price_per_kg=round(price, 3),
                    blank_ratio=round(ratio, 3),
                    machinability_factor=round(machinability_factor, 2),
                    default_blank_form=default_blank_form,
                    default_pre_process=meta["default_pre_process"],
                    default_heat_treatment=meta["default_heat_treatment"],
                    default_surface_finish=meta["default_surface_finish"],
                    base_machining_notes=meta["base_machining_notes"],
                    notes=meta["notes"],
                )
            )
        return materials

    def collect_treatment_catalog(self) -> List[TreatmentPreset]:
        if self.treat_table.rowCount() == 0:
            raise ValueError("热处理与表面处理库不能为空，至少需保留 1 项工艺。")
        treatments: List[TreatmentPreset] = []
        seen: set[str] = set()
        for row in range(self.treat_table.rowCount()):
            code_it = self.treat_table.item(row, 0)
            name_it = self.treat_table.item(row, 1)
            kind_w = self.treat_table.cellWidget(row, 2)
            kw_it = self.treat_table.item(row, 3)
            price_w = self.treat_table.cellWidget(row, 4)
            min_w = self.treat_table.cellWidget(row, 5)
            lead_w = self.treat_table.cellWidget(row, 6)
            note_it = self.treat_table.item(row, 7)

            code = code_it.text().strip() if code_it else ""
            name = name_it.text().strip() if name_it else ""
            kind = str(kind_w.currentData() or "heat_treat") if isinstance(kind_w, QComboBox) else "heat_treat"
            keywords = kw_it.text().strip() if kw_it else ""
            if isinstance(price_w, QDoubleSpinBox):
                price_w.interpretText()
                price = price_w.value()
            else:
                price = 3.0
            if isinstance(min_w, QDoubleSpinBox):
                min_w.interpretText()
                batch_min = min_w.value()
            else:
                batch_min = 80.0
            if isinstance(lead_w, QDoubleSpinBox):
                lead_w.interpretText()
                lead_days = lead_w.value()
            else:
                lead_days = 2.0
            notes = note_it.text().strip() if note_it else ""

            if not code:
                raise ValueError(f"热处理/表面处理库第 {row + 1} 行「工艺代码」不能为空。")
            if not name:
                raise ValueError(f"热处理/表面处理库第 {row + 1} 行「工艺名称」不能为空。")
            if code in seen:
                raise ValueError(f"热处理/表面处理库存在重复工艺代码：{code}（第 {row + 1} 行）")
            seen.add(code)
            treatments.append(
                TreatmentPreset(
                    code=code,
                    name=name,
                    kind=kind,  # type: ignore[arg-type]
                    keywords=keywords,
                    price_per_kg=round(price, 3),
                    batch_min_rmb=round(batch_min, 2),
                    lead_days=round(lead_days, 2),
                    notes=notes,
                )
            )
        return treatments

    def collect_operation_presets(self) -> List[OperationPreset]:
        if self.op_table.rowCount() == 0:
            raise ValueError("标准工序模板库不能为空，至少需保留 1 项模板。")
        ops: List[OperationPreset] = []
        seen: set[str] = set()
        for row in range(self.op_table.rowCount()):
            code_it = self.op_table.item(row, 0)
            name_it = self.op_table.item(row, 1)
            type_w = self.op_table.cellWidget(row, 2)
            wc_w = self.op_table.cellWidget(row, 3)
            eq_w = self.op_table.cellWidget(row, 4)
            setup_w = self.op_table.cellWidget(row, 5)
            run_w = self.op_table.cellWidget(row, 6)
            desc_it = self.op_table.item(row, 7)

            code = code_it.text().strip() if code_it else ""
            name = name_it.text().strip() if name_it else ""
            step_type = str(type_w.currentData() or "inhouse") if isinstance(type_w, QComboBox) else "inhouse"
            wc = wc_w.currentText().strip() if isinstance(wc_w, QComboBox) else "铣削/CNC"
            eq_code: Optional[str] = None
            if step_type == "inhouse" and isinstance(eq_w, QComboBox):
                eq_code = str(eq_w.currentData() or "").strip() or None
            if isinstance(setup_w, QDoubleSpinBox):
                setup_w.interpretText()
                setup_min = setup_w.value() if step_type == "inhouse" else 0.0
            else:
                setup_min = 0.0
            if isinstance(run_w, QDoubleSpinBox):
                run_w.interpretText()
                run_min = run_w.value() if step_type == "inhouse" else 0.0
            else:
                run_min = 0.0
            desc = desc_it.text().strip() if desc_it else ""

            if not code:
                raise ValueError(f"标准工序模板库第 {row + 1} 行「模板编码」不能为空。")
            if not name:
                raise ValueError(f"标准工序模板库第 {row + 1} 行「工序名称」不能为空。")
            if code in seen:
                raise ValueError(f"标准工序模板库存在重复模板编码：{code}（第 {row + 1} 行）")
            seen.add(code)
            ops.append(
                OperationPreset(
                    code=code,
                    name=name,
                    step_type=step_type,  # type: ignore[arg-type]
                    workcenter=wc,
                    equipment_code=eq_code,
                    default_setup_min=round(setup_min, 2),
                    default_run_min=round(run_min, 2),
                    default_description=desc,
                )
            )
        return ops

    def collect_rates(self) -> ShopRatesConfig:
        if not self._tables_populated and self._pending_rates is not None:
            return self._pending_rates.model_copy(deep=True)
        equips = self.collect_equipment_catalog()
        materials = self.collect_material_catalog()
        treatments = self.collect_treatment_catalog()
        operations = self.collect_operation_presets()

        for sp in (
            self.ht_min_spin,
            self.sf_min_spin,
            self.proc_lead_spin,
            self.ht_lead_spin,
            self.sf_lead_spin,
            self.batch_sets_spin,
            self.overhead_spin,
            self.profit_spin,
            self.vat_spin,
            self.final_asm_spin,
        ):
            sp.interpretText()

        wcs: Dict[str, WorkcenterConfig] = {}
        for row, wc_name in enumerate(WORKCENTER_ORDER):
            rate_w = self.wc_table.cellWidget(row, 1)
            cnt_w = self.wc_table.cellWidget(row, 2)
            hrs_w = self.wc_table.cellWidget(row, 3)
            eff_w = self.wc_table.cellWidget(row, 4)
            equip_item = self.wc_table.item(row, 5)
            if isinstance(rate_w, QDoubleSpinBox):
                rate_w.interpretText()
            if isinstance(cnt_w, QSpinBox):
                cnt_w.interpretText()
            if isinstance(hrs_w, QDoubleSpinBox):
                hrs_w.interpretText()
            if isinstance(eff_w, QDoubleSpinBox):
                eff_w.interpretText()
            wcs[wc_name] = WorkcenterConfig(
                name=wc_name,
                hourly_rate=rate_w.value() if isinstance(rate_w, QDoubleSpinBox) else 55.0,
                machine_count=cnt_w.value() if isinstance(cnt_w, QSpinBox) else 1,
                daily_hours=hrs_w.value() if isinstance(hrs_w, QDoubleSpinBox) else 8.0,
                efficiency=eff_w.value() if isinstance(eff_w, QDoubleSpinBox) else 0.85,
                equipment_label=equip_item.text().strip() if equip_item else "",
            )

        return ShopRatesConfig(
            preset_name=self._current_preset_name,
            workcenters=wcs,
            equipment_catalog=equips,
            material_catalog=materials,
            treatment_catalog=treatments,
            operation_presets=operations,
            heat_treat_batch_min_rmb=self.ht_min_spin.value(),
            surface_treat_batch_min_rmb=self.sf_min_spin.value(),
            material_procurement_lead_days=self.proc_lead_spin.value(),
            external_heat_treat_lead_days=self.ht_lead_spin.value(),
            external_surface_treat_lead_days=self.sf_lead_spin.value(),
            final_assembly_hours_per_set=self.final_asm_spin.value(),
            batch_sets=self.batch_sets_spin.value(),
            overhead_pct=self.overhead_spin.value(),
            profit_pct=self.profit_spin.value(),
            vat_pct=self.vat_spin.value(),
            include_vat=self.include_vat_chk.isChecked(),
        )

    def emit_current_rates(self) -> None:
        try:
            cfg = self.collect_rates()
        except ValueError as exc:
            QMessageBox.warning(self, "参数校验失败", str(exc))
            return
        self.rates_changed.emit(cfg)

    # ------------------------------------------------------------------
    # 3 Factory Presets
    # ------------------------------------------------------------------
    def apply_workshop_preset(self) -> None:
        cfg = ShopRatesConfig.workshop_standard_rates()
        self.load_rates(cfg)
        self._highlight_active_preset_btn("workshop")
        self.rates_changed.emit(cfg)

    def apply_market_preset(self) -> None:
        """Backward-compatible alias applying the default workshop standard rates."""
        self.apply_workshop_preset()

    def apply_flat40_preset(self) -> None:
        cfg = ShopRatesConfig.factory_flat_40_rates()
        self.load_rates(cfg)
        self._highlight_active_preset_btn("flat40")
        self.rates_changed.emit(cfg)

    def apply_high_tier_preset(self) -> None:
        cfg = ShopRatesConfig.high_tier_outsource_rates()
        self.load_rates(cfg)
        self._highlight_active_preset_btn("high_tier")
        self.rates_changed.emit(cfg)

    # ------------------------------------------------------------------
    # Standalone & Unified Persistence APIs
    # ------------------------------------------------------------------
    def save_equipment_catalog(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "equipment_catalog.json")
        cfg = self.collect_rates()
        saved = cfg.save_equipment_catalog(target)
        self.rates_changed.emit(cfg)
        return saved

    def save_equipment_catalog_file(self, path: Optional[Path] = None) -> Path:
        """Alias for save_equipment_catalog."""
        return self.save_equipment_catalog(path)

    def load_equipment_catalog(self, path: Optional[Path] = None) -> List[EquipmentPreset]:
        self.ensure_tables_populated()
        target = path or (self.config_dir / "equipment_catalog.json")
        catalog = ShopRatesConfig.load_equipment_catalog(target)
        self._populate_equip_table(catalog)
        cfg = self.collect_rates()
        self.rates_changed.emit(cfg)
        return catalog

    def save_material_catalog(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "material_catalog.json")
        cfg = self.collect_rates()
        saved = cfg.save_material_catalog(target)
        self.rates_changed.emit(cfg)
        return saved

    def load_material_catalog(self, path: Optional[Path] = None) -> List[MaterialPreset]:
        self.ensure_tables_populated()
        target = path or (self.config_dir / "material_catalog.json")
        catalog = ShopRatesConfig.load_material_catalog(target)
        self._populate_material_table(catalog)
        cfg = self.collect_rates()
        self.rates_changed.emit(cfg)
        return catalog

    def save_treatment_catalog(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "treatment_catalog.json")
        cfg = self.collect_rates()
        saved = cfg.save_treatment_catalog(target)
        self.rates_changed.emit(cfg)
        return saved

    def load_treatment_catalog(self, path: Optional[Path] = None) -> List[TreatmentPreset]:
        self.ensure_tables_populated()
        target = path or (self.config_dir / "treatment_catalog.json")
        catalog = ShopRatesConfig.load_treatment_catalog(target)
        self._populate_treatment_table(catalog)
        cfg = self.collect_rates()
        self.rates_changed.emit(cfg)
        return catalog

    def save_operation_presets(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "operation_presets.json")
        cfg = self.collect_rates()
        saved = cfg.save_operation_presets(target)
        self.rates_changed.emit(cfg)
        return saved

    def load_operation_presets(self, path: Optional[Path] = None) -> List[OperationPreset]:
        self.ensure_tables_populated()
        target = path or (self.config_dir / "operation_presets.json")
        presets = ShopRatesConfig.load_operation_presets(target)
        self._populate_operation_table(presets)
        cfg = self.collect_rates()
        self.rates_changed.emit(cfg)
        return presets

    def save_config(self, path: Optional[Path] = None) -> Path:
        target = path or (self.config_dir / "shop_rates.json")
        cfg = self.collect_rates()
        cfg.save_all_presets(target.parent)
        if target.name != "shop_rates.json":
            target.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
        return target

    def load_config(self, path: Optional[Path] = None) -> ShopRatesConfig:
        target = path or (self.config_dir / "shop_rates.json")
        if not target.exists():
            raise FileNotFoundError(f"尚未保存费率配置文件: {target}")
        if target.name == "shop_rates.json":
            cfg = ShopRatesConfig.load_all_presets(target.parent, bootstrap=False)
        else:
            cfg = ShopRatesConfig.load_with_equipment_overlay(target)
        self.load_rates(cfg)
        self.rates_changed.emit(cfg)
        return cfg

    def export_preset_bundle(self, path: str | Path) -> Path:
        cfg = self.collect_rates()
        return cfg.export_preset_bundle(path)

    def import_preset_bundle(self, path: str | Path) -> ShopRatesConfig:
        cfg = ShopRatesConfig.import_preset_bundle(path)
        self.load_rates(cfg)
        self.rates_changed.emit(cfg)
        return cfg

    # ------------------------------------------------------------------
    # File Dialog Handlers
    # ------------------------------------------------------------------
    def _on_save_equip_clicked(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "保存预置设备与机时价格库",
            str(self.config_dir / "equipment_catalog.json"),
            "JSON 文件 (*.json)",
        )
        if not out_str:
            return
        try:
            saved = self.save_equipment_catalog(Path(out_str))
            QMessageBox.information(self, "保存成功", f"设备与机时价格库已保存并应用重算：\n{saved}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存设备库失败:\n{exc}")

    def _on_import_equip_clicked(self) -> None:
        in_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入预置设备与机时价格库",
            str(self.config_dir if self.config_dir.exists() else Path.home()),
            "JSON 文件 (*.json)",
        )
        if not in_str:
            return
        try:
            catalog = self.load_equipment_catalog(Path(in_str))
            QMessageBox.information(self, "导入成功", f"已成功导入 {len(catalog)} 台预置设备参数并立即重算总成本。")
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"导入设备库失败:\n{exc}")

    def _on_save_mat_clicked(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "保存材料与基础加工库",
            str(self.config_dir / "material_catalog.json"),
            "JSON 文件 (*.json)",
        )
        if not out_str:
            return
        try:
            saved = self.save_material_catalog(Path(out_str))
            QMessageBox.information(self, "保存成功", f"材料与基础加工库已保存并应用重算：\n{saved}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存材料库失败:\n{exc}")

    def _on_import_mat_clicked(self) -> None:
        in_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入材料与基础加工库",
            str(self.config_dir if self.config_dir.exists() else Path.home()),
            "JSON 文件 (*.json)",
        )
        if not in_str:
            return
        try:
            catalog = self.load_material_catalog(Path(in_str))
            QMessageBox.information(self, "导入成功", f"已成功导入 {len(catalog)} 种材料参数并立即重算总成本。")
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"导入材料库失败:\n{exc}")

    def _on_save_treat_clicked(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "保存热处理与表面处理库",
            str(self.config_dir / "treatment_catalog.json"),
            "JSON 文件 (*.json)",
        )
        if not out_str:
            return
        try:
            saved = self.save_treatment_catalog(Path(out_str))
            QMessageBox.information(self, "保存成功", f"热处理与表面处理库已保存并应用重算：\n{saved}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存热/表处理库失败:\n{exc}")

    def _on_import_treat_clicked(self) -> None:
        in_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入热处理与表面处理库",
            str(self.config_dir if self.config_dir.exists() else Path.home()),
            "JSON 文件 (*.json)",
        )
        if not in_str:
            return
        try:
            catalog = self.load_treatment_catalog(Path(in_str))
            QMessageBox.information(self, "导入成功", f"已成功导入 {len(catalog)} 项热/表处理工艺并立即重算总成本。")
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"导入热/表处理库失败:\n{exc}")

    def _on_save_op_clicked(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "保存标准工序模板库",
            str(self.config_dir / "operation_presets.json"),
            "JSON 文件 (*.json)",
        )
        if not out_str:
            return
        try:
            saved = self.save_operation_presets(Path(out_str))
            QMessageBox.information(self, "保存成功", f"标准工序模板库已保存并更新：\n{saved}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存标准工序模板库失败:\n{exc}")

    def _on_import_op_clicked(self) -> None:
        in_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入标准工序模板库",
            str(self.config_dir if self.config_dir.exists() else Path.home()),
            "JSON 文件 (*.json)",
        )
        if not in_str:
            return
        try:
            presets = self.load_operation_presets(Path(in_str))
            QMessageBox.information(self, "导入成功", f"已成功导入 {len(presets)} 项标准工序模板。")
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"导入标准工序模板库失败:\n{exc}")

    def _on_save_clicked(self) -> None:
        try:
            saved = self.save_config()
            self.emit_current_rates()
            cdir = saved.parent
            QMessageBox.information(
                self,
                "保存成功",
                f"全部 5 项基础参数预置库已保存至目录 {cdir}：\n"
                f"- shop_rates.json\n"
                f"- equipment_catalog.json\n"
                f"- material_catalog.json\n"
                f"- treatment_catalog.json\n"
                f"- operation_presets.json",
            )
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存全部基础参数失败:\n{exc}")

    def _on_export_bundle_clicked(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "导出工厂基础参数预置包",
            str(self.config_dir / "工厂基础参数预置包.json"),
            "JSON 文件 (*.json)",
        )
        if not out_str:
            return
        try:
            saved = self.export_preset_bundle(Path(out_str))
            QMessageBox.information(
                self,
                "导出成功",
                f"工厂基础参数预置包（含设备/材料/热表处理/标准工序/产能商业参数）已导出至：\n{saved}",
            )
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", f"导出基础参数预置包失败:\n{exc}")

    def _on_import_bundle_clicked(self) -> None:
        in_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入工厂基础参数预置包",
            str(self.config_dir if self.config_dir.exists() else Path.home()),
            "JSON 文件 (*.json)",
        )
        if not in_str:
            return
        try:
            cfg = self.import_preset_bundle(Path(in_str))
            QMessageBox.information(
                self,
                "导入成功",
                f"已成功导入基础参数预置包「{cfg.preset_name}」并立即重算全项目总成本：\n"
                f"- 设备库：{len(cfg.equipment_catalog)} 台\n"
                f"- 材料库：{len(cfg.material_catalog)} 种\n"
                f"- 热/表处理库：{len(cfg.treatment_catalog)} 项\n"
                f"- 标准工序模板库：{len(cfg.operation_presets)} 项",
            )
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", f"导入基础参数预置包失败:\n{exc}")
