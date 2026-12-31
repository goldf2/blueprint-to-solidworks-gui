"""Multi-project ledger, quote snapshot history, database lifecycle bar, and cross-project process reuse dialog."""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from mfg_quote.database import (
    HistoricalPartMatch,
    ProcessDatabase,
    ProjectRecord,
    QuoteSnapshotRecord,
    parse_iso_timestamp,
)
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import PartItem
from mfg_quote.workspace_docs import COMPANION_DOCS_DIRNAME


def _format_local_ts(iso_str: str) -> str:
    dt = parse_iso_timestamp(iso_str)
    if dt is None:
        return iso_str[:19] if iso_str else "-"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


class ProjectLibraryDialog(QDialog):
    """Two-tab dialog for multi-project ledger/snapshots, DB lifecycle management, and historical process reuse."""

    project_open_requested = Signal(str, str, str)  # bom_path, specs_dir, blueprints_dir
    open_companion_dir_requested = Signal(str)  # drawing_root_dir
    save_snapshot_requested = Signal(str, str)  # snapshot_label, notes
    apply_history_steps_requested = Signal(
        str, object, str, bool, str
    )  # target_drawing_no, steps, reviewer_note, include_note, source_label

    db_create_requested = Signal()
    db_open_requested = Signal()
    db_import_requested = Signal()
    db_export_requested = Signal()
    db_save_requested = Signal()

    def __init__(
        self,
        db: ProcessDatabase,
        *,
        current_project_key: str = "",
        target_part: Optional[PartItem] = None,
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("设备零件数据库 — 多项目台账与跨项目历史工艺库")
        self.resize(1180, 740)
        self.setMinimumSize(900, 560)

        self._db: ProcessDatabase = db
        self._current_project_key: str = current_project_key
        self._target_part: Optional[PartItem] = target_part
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")

        self._projects: List[ProjectRecord] = []
        self._snapshots: List[QuoteSnapshotRecord] = []
        self._matches: List[HistoricalPartMatch] = []

        self._build_ui()
        self.apply_theme(self._palette)
        self._refresh_db_header()
        self._refresh_target_part_banner()
        self.refresh_projects()
        self.run_history_search()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(10, 10, 10, 10)
        root_lay.setSpacing(8)

        # Always-visible Database Lifecycle Header Bar
        self.db_bar = QFrame()
        self.db_bar.setObjectName("summaryCard")
        db_lay = QHBoxLayout(self.db_bar)
        db_lay.setContentsMargins(10, 6, 10, 6)
        db_lay.setSpacing(6)

        self.lbl_db_icon = QLabel()
        self.lbl_db_icon.setFixedSize(16, 16)
        db_lay.addWidget(self.lbl_db_icon)

        self.lbl_active_db = QLabel("当前数据库：mfg_quote.db")
        self.lbl_active_db.setObjectName("panelTitle")
        db_lay.addWidget(self.lbl_active_db, 1)

        self.btn_db_new = QPushButton("新建数据库")
        self.btn_db_open = QPushButton("打开数据库")
        self.btn_db_import = QPushButton("导入合并")
        self.btn_db_export = QPushButton("导出备份")
        self.btn_db_save = QPushButton("保存数据库")
        self.btn_db_save.setObjectName("primaryBtn")

        self.btn_db_new.setToolTip("新建一个空白设备与零件工艺 SQLite 数据库 (.db)")
        self.btn_db_open.setToolTip("打开并切换到本地已有的设备零件数据库 (.db / .sqlite)")
        self.btn_db_import.setToolTip("从外部 .db / .sqlite / .json 备份文件导入并合并到当前数据库")
        self.btn_db_export.setToolTip("将当前数据库一致导出备份为 .db 或 .json 文件")
        self.btn_db_save.setToolTip("保存当前项目、设备预置参数库并执行 WAL 落盘检查点")

        self.btn_db_new.clicked.connect(self.db_create_requested.emit)
        self.btn_db_open.clicked.connect(self.db_open_requested.emit)
        self.btn_db_import.clicked.connect(self.db_import_requested.emit)
        self.btn_db_export.clicked.connect(self.db_export_requested.emit)
        self.btn_db_save.clicked.connect(self.db_save_requested.emit)

        for btn in (
            self.btn_db_new,
            self.btn_db_open,
            self.btn_db_import,
            self.btn_db_export,
            self.btn_db_save,
        ):
            btn.setProperty("compact", "true")
            btn.setFixedHeight(28)
            btn.setIconSize(QSize(14, 14))
            db_lay.addWidget(btn)

        root_lay.addWidget(self.db_bar)

        # Two-Tab Body
        self.tabs = QTabWidget()
        self.tabs.setIconSize(QSize(15, 15))
        self.tabs.addTab(self._build_tab_projects(), "多项目台账与报价快照")
        self.tabs.addTab(self._build_tab_history(), "跨项目历史工艺复用库")
        root_lay.addWidget(self.tabs, 1)

        # Bottom Close Row
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        self.lbl_footer_hint = QLabel("提示：台账记录仅索引本地数据库，删除台账不会删除任何图纸或 BOM 原文件。")
        self.lbl_footer_hint.setObjectName("mutedLabel")
        footer.addWidget(self.lbl_footer_hint, 1)

        self.btn_close = QPushButton("关闭")
        self.btn_close.setFixedHeight(28)
        self.btn_close.clicked.connect(self.close)
        footer.addWidget(self.btn_close)
        root_lay.addLayout(footer)

    def _build_tab_projects(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)

        self.proj_search_edit = QLineEdit()
        self.proj_search_edit.setPlaceholderText("搜索项目名称、BOM 路径、图纸目录或费率方案...")
        self.proj_search_edit.textChanged.connect(self.refresh_projects)
        bar.addWidget(self.proj_search_edit, 1)

        self.btn_proj_refresh = QPushButton("刷新")
        self.btn_proj_open = QPushButton("打开选中项目")
        self.btn_proj_open.setObjectName("primaryBtn")
        self.btn_save_snapshot = QPushButton("保存当前报价快照")
        self.btn_open_companion_dir = QPushButton(f"打开 {COMPANION_DOCS_DIRNAME} 目录")
        self.btn_proj_delete = QPushButton("删除台账记录")
        self.btn_proj_delete.setObjectName("dangerBtn")

        self.btn_proj_refresh.clicked.connect(self.refresh_projects)
        self.btn_proj_open.clicked.connect(self._on_open_selected_project)
        self.btn_save_snapshot.clicked.connect(self._on_save_snapshot_clicked)
        self.btn_open_companion_dir.clicked.connect(self._on_open_companion_dir_clicked)
        self.btn_proj_delete.clicked.connect(self._on_delete_selected_project)

        for btn in (
            self.btn_proj_refresh,
            self.btn_proj_open,
            self.btn_save_snapshot,
            self.btn_open_companion_dir,
            self.btn_proj_delete,
        ):
            btn.setProperty("compact", "true")
            btn.setFixedHeight(28)
            btn.setIconSize(QSize(14, 14))
            bar.addWidget(btn)
        lay.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Vertical)

        # Top: Projects Table
        proj_box = QWidget()
        proj_box_lay = QVBoxLayout(proj_box)
        proj_box_lay.setContentsMargins(0, 0, 0, 0)
        proj_box_lay.setSpacing(4)

        self.lbl_projects_count = QLabel("已入库项目：0 个")
        self.lbl_projects_count.setObjectName("sectionHint")
        proj_box_lay.addWidget(self.lbl_projects_count)

        self.projects_table = QTableWidget(0, 8)
        self.projects_table.setHorizontalHeaderLabels([
            "项目名称",
            "图纸目录",
            "零件数",
            "复审进度",
            "总工时(h)",
            "自制成本(元)",
            "含税总报价(元)",
            "更新时间",
        ])
        self.projects_table.setAlternatingRowColors(True)
        self.projects_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.projects_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.projects_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.projects_table.itemSelectionChanged.connect(self.refresh_snapshots)
        self.projects_table.cellDoubleClicked.connect(lambda _r, _c: self._on_open_selected_project())

        p_hdr = self.projects_table.horizontalHeader()
        p_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (0, 2, 3, 4, 5, 6, 7):
            p_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        proj_box_lay.addWidget(self.projects_table, 1)
        splitter.addWidget(proj_box)

        # Bottom: Snapshots Table
        snap_box = QWidget()
        snap_box_lay = QVBoxLayout(snap_box)
        snap_box_lay.setContentsMargins(0, 4, 0, 0)
        snap_box_lay.setSpacing(4)

        self.lbl_snapshots_title = QLabel("选中项目的历史报价快照（0 条）")
        self.lbl_snapshots_title.setObjectName("sectionHint")
        snap_box_lay.addWidget(self.lbl_snapshots_title)

        self.snapshots_table = QTableWidget(0, 10)
        self.snapshots_table.setHorizontalHeaderLabels([
            "快照名称",
            "费率方案",
            "批量",
            "自制成本",
            "外购成本",
            "直接成本",
            "最终报价",
            "复审进度",
            "时间",
            "备注",
        ])
        self.snapshots_table.setAlternatingRowColors(True)
        self.snapshots_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.snapshots_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.snapshots_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        s_hdr = self.snapshots_table.horizontalHeader()
        s_hdr.setSectionResizeMode(9, QHeaderView.ResizeMode.Stretch)
        for col in range(9):
            s_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        snap_box_lay.addWidget(self.snapshots_table, 1)
        splitter.addWidget(snap_box)

        splitter.setSizes([340, 220])
        lay.addWidget(splitter, 1)
        return tab

    def _build_tab_history(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self.lbl_target_part = QLabel("当前目标零件：未选中")
        self.lbl_target_part.setObjectName("metaCard")
        lay.addWidget(self.lbl_target_part)

        f_bar = QHBoxLayout()
        f_bar.setSpacing(6)

        self.hist_search_edit = QLineEdit()
        self.hist_search_edit.setPlaceholderText("输入图号 / 零件名称 / 加工特征关键词...")
        self.hist_search_edit.returnPressed.connect(self.run_history_search)
        f_bar.addWidget(self.hist_search_edit, 2)

        self.hist_material_edit = QLineEdit()
        self.hist_material_edit.setPlaceholderText("材料筛选 (如 45 / Q235 / HT250)")
        self.hist_material_edit.setFixedWidth(185)
        self.hist_material_edit.returnPressed.connect(self.run_history_search)
        f_bar.addWidget(self.hist_material_edit)

        self.chk_reviewed_only = QCheckBox("仅看已复审/已调整")
        self.chk_reviewed_only.toggled.connect(self.run_history_search)
        f_bar.addWidget(self.chk_reviewed_only)

        self.btn_hist_search = QPushButton("检索")
        self.btn_hist_search.setObjectName("primaryBtn")
        self.btn_hist_search.setProperty("compact", "true")
        self.btn_hist_search.setFixedHeight(28)
        self.btn_hist_search.setIconSize(QSize(14, 14))
        self.btn_hist_search.clicked.connect(self.run_history_search)
        f_bar.addWidget(self.btn_hist_search)
        lay.addLayout(f_bar)

        splitter = QSplitter(Qt.Orientation.Vertical)

        # Top: Historical Matches Table
        match_box = QWidget()
        match_lay = QVBoxLayout(match_box)
        match_lay.setContentsMargins(0, 0, 0, 0)
        match_lay.setSpacing(4)

        self.lbl_hist_count = QLabel("历史工艺匹配结果：0 条")
        self.lbl_hist_count.setObjectName("sectionHint")
        match_lay.addWidget(self.lbl_hist_count)

        self.history_table = QTableWidget(0, 10)
        self.history_table.setHorizontalHeaderLabels([
            "来源项目",
            "图号",
            "零件名称",
            "材料",
            "净重(kg)",
            "复审状态",
            "工序简览",
            "总工时(h)",
            "单件成本(元)",
            "匹配度",
        ])
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.history_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.history_table.itemSelectionChanged.connect(self._populate_preview_steps)

        h_hdr = self.history_table.horizontalHeader()
        h_hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        for col in (0, 1, 2, 3, 4, 5, 7, 8, 9):
            h_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        match_lay.addWidget(self.history_table, 1)
        splitter.addWidget(match_box)

        # Bottom: Preview Steps Table + Apply Action Bar
        prev_box = QWidget()
        prev_lay = QVBoxLayout(prev_box)
        prev_lay.setContentsMargins(0, 4, 0, 0)
        prev_lay.setSpacing(5)

        prev_hdr = QHBoxLayout()
        self.lbl_preview_title = QLabel("选中历史零件工序明细预览")
        self.lbl_preview_title.setObjectName("sectionHint")
        prev_hdr.addWidget(self.lbl_preview_title, 1)

        self.chk_include_note = QCheckBox("一并带入历史复审备注")
        self.chk_include_note.setChecked(True)
        prev_hdr.addWidget(self.chk_include_note)

        self.btn_apply_history = QPushButton("套用此工艺到当前零件")
        self.btn_apply_history.setObjectName("successBtn")
        self.btn_apply_history.setProperty("compact", "true")
        self.btn_apply_history.setFixedHeight(28)
        self.btn_apply_history.setIconSize(QSize(14, 14))
        self.btn_apply_history.clicked.connect(self._on_apply_history_clicked)
        prev_hdr.addWidget(self.btn_apply_history)
        prev_lay.addLayout(prev_hdr)

        self.preview_steps_table = QTableWidget(0, 7)
        self.preview_steps_table.setHorizontalHeaderLabels([
            "工序号",
            "工序名称",
            "工种",
            "设备",
            "准备(分)",
            "单件(分)",
            "工序内容",
        ])
        self.preview_steps_table.setAlternatingRowColors(True)
        self.preview_steps_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.preview_steps_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        ps_hdr = self.preview_steps_table.horizontalHeader()
        ps_hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        for col in range(6):
            ps_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        prev_lay.addWidget(self.preview_steps_table, 1)
        splitter.addWidget(prev_box)

        splitter.setSizes([310, 220])
        lay.addWidget(splitter, 1)
        return tab

    # ------------------------------------------------------------------
    # Theme & Context Management
    # ------------------------------------------------------------------
    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        fg = palette.text_secondary
        dis = palette.text_disabled
        white = "#ffffff"

        db_icon = make_icon("database", palette.kpi_accent_fg, disabled_color=dis, size=16)
        self.lbl_db_icon.setPixmap(db_icon.pixmap(16, 16))

        self.btn_db_new.setIcon(make_icon("plus", fg, disabled_color=dis, size=14))
        self.btn_db_open.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))
        self.btn_db_import.setIcon(make_icon("import", fg, disabled_color=dis, size=14))
        self.btn_db_export.setIcon(make_icon("export", fg, disabled_color=dis, size=14))
        self.btn_db_save.setIcon(make_icon("save", white, disabled_color=dis, size=14))

        self.tabs.setTabIcon(0, make_icon("database", fg, disabled_color=dis, size=15))
        self.tabs.setTabIcon(1, make_icon("history", fg, disabled_color=dis, size=15))

        self.btn_proj_refresh.setIcon(make_icon("refresh", fg, disabled_color=dis, size=14))
        self.btn_proj_open.setIcon(make_icon("folder", white, disabled_color=dis, size=14))
        self.btn_save_snapshot.setIcon(make_icon("save", fg, disabled_color=dis, size=14))
        self.btn_open_companion_dir.setIcon(make_icon("external-link", fg, disabled_color=dis, size=14))
        self.btn_proj_delete.setIcon(make_icon("trash", white, disabled_color=dis, size=14))

        self.btn_hist_search.setIcon(make_icon("search", white, disabled_color=dis, size=14))
        self.btn_apply_history.setIcon(make_icon("check", white, disabled_color=dis, size=14))

        self._restyle_history_rows()
        self._populate_preview_steps()

    def set_database(self, db: ProcessDatabase) -> None:
        self._db = db
        self._refresh_db_header()
        self.refresh_projects()
        self.run_history_search()

    def set_current_context(
        self,
        *,
        current_project_key: str = "",
        target_part: Optional[PartItem] = None,
    ) -> None:
        self._current_project_key = current_project_key
        self._target_part = target_part
        self._refresh_target_part_banner()

    def open_history_tab_for_part(self, part: Optional[PartItem]) -> None:
        self._target_part = part
        self._refresh_target_part_banner()
        self.tabs.setCurrentIndex(1)
        if part is not None:
            self.hist_search_edit.setText(part.name or part.drawing_no)
            self.hist_material_edit.setText(part.material or "")
        self.run_history_search()

    def _refresh_db_header(self) -> None:
        db_name = self._db.db_path.name
        self.lbl_active_db.setText(f"当前数据库：{db_name}")
        self.lbl_active_db.setToolTip(str(self._db.db_path))

    def _refresh_target_part_banner(self) -> None:
        if self._target_part is None:
            self.lbl_target_part.setText("当前目标零件：未选中（可先浏览历史工艺；在 Tab 1 选中零件后可一键套用）")
            self.btn_apply_history.setEnabled(False)
        else:
            p = self._target_part
            self.lbl_target_part.setText(
                f"当前待套用目标零件：{p.drawing_no} — {p.name} | 材料：{p.material} | 净重：{p.effective_weight_kg:.3f} kg | 类别：{p.category}"
            )
            self.btn_apply_history.setEnabled(bool(self._matches))

    # ------------------------------------------------------------------
    # Tab 1: Projects & Snapshots
    # ------------------------------------------------------------------
    def refresh_projects(self) -> None:
        kw = self.proj_search_edit.text().strip()
        self._projects = self._db.list_projects(search=kw)
        self.lbl_projects_count.setText(f"已入库项目：{len(self._projects)} 个")

        self.projects_table.setRowCount(len(self._projects))
        for r, proj in enumerate(self._projects):
            rev_text = f"{proj.reviewed_parts}/{proj.total_parts} (调{proj.adjusted_parts}/疑{proj.flagged_parts})"
            vals = [
                proj.project_name,
                proj.drawing_root_dir or proj.bom_path or "-",
                str(proj.total_parts),
                rev_text,
                f"{proj.total_hours:,.1f}",
                f"{proj.self_made_cost:,.2f}",
                f"{proj.grand_total_quote:,.2f}",
                _format_local_ts(proj.updated_at),
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (2, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                elif c in (3, 7):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if c == 0:
                    item.setToolTip(f"BOM: {proj.bom_path}\n图纸目录: {proj.drawing_root_dir}")
                self.projects_table.setItem(r, c, item)

        if self._projects:
            select_row = 0
            if self._current_project_key:
                for idx, proj in enumerate(self._projects):
                    if proj.project_key == self._current_project_key:
                        select_row = idx
                        break
            self.projects_table.selectRow(select_row)
        else:
            self._snapshots = []
            self.snapshots_table.setRowCount(0)
            self.lbl_snapshots_title.setText("选中项目的历史报价快照（0 条）")

    def selected_project(self) -> Optional[ProjectRecord]:
        row = self.projects_table.currentRow()
        if 0 <= row < len(self._projects):
            return self._projects[row]
        return None

    def refresh_snapshots(self) -> None:
        proj = self.selected_project()
        if proj is None:
            self._snapshots = []
            self.snapshots_table.setRowCount(0)
            self.lbl_snapshots_title.setText("选中项目的历史报价快照（0 条）")
            return

        self._snapshots = self._db.list_snapshots(proj.id)
        self.lbl_snapshots_title.setText(
            f"「{proj.project_name}」历史报价快照（{len(self._snapshots)} 条）"
        )
        self.snapshots_table.setRowCount(len(self._snapshots))
        for r, snap in enumerate(self._snapshots):
            vals = [
                snap.snapshot_label,
                snap.preset_name,
                f"{snap.batch_sets} 台",
                f"{snap.self_made_cost:,.2f}",
                f"{snap.purchased_cost:,.2f}",
                f"{snap.direct_cost_subtotal:,.2f}",
                f"{snap.grand_total_quote:,.2f}",
                f"{snap.reviewed_parts}/{snap.total_parts}",
                _format_local_ts(snap.created_at),
                snap.notes,
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (2, 3, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                elif c in (7, 8):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.snapshots_table.setItem(r, c, item)

    def _on_open_selected_project(self) -> None:
        proj = self.selected_project()
        if proj is None:
            QMessageBox.information(self, "提示", "请先在上方项目台账中选择一个项目。")
            return
        if not proj.bom_path:
            QMessageBox.warning(self, "缺少 BOM 路径", f"项目「{proj.project_name}」未记录有效 BOM 文件路径。")
            return
        self.project_open_requested.emit(proj.bom_path, proj.specs_dir, proj.blueprints_dir)

    def _on_save_snapshot_clicked(self) -> None:
        default_label = f"报价快照 {_dt.datetime.now().strftime('%Y-%m-%d %H:%M')}"
        label, ok = QInputDialog.getText(
            self,
            "保存当前报价快照",
            "请输入报价快照名称（例如：初版报价 / 客户议价版）：",
            text=default_label,
        )
        if not ok or not label.strip():
            return
        notes, ok_notes = QInputDialog.getText(
            self,
            "快照备注（可选）",
            "请输入快照说明或议价备注（可留空）：",
            text="",
        )
        if not ok_notes:
            return
        self.save_snapshot_requested.emit(label.strip(), notes.strip())

    def _on_open_companion_dir_clicked(self) -> None:
        proj = self.selected_project()
        if proj is None:
            QMessageBox.information(self, "提示", "请先在上方项目台账中选择一个项目。")
            return
        root_str = proj.drawing_root_dir.strip()
        if not root_str and proj.bom_path:
            root_str = str(Path(proj.bom_path).parent)
        if not root_str:
            QMessageBox.warning(self, "无图纸目录", "该项目未关联图纸目录。")
            return
        self.open_companion_dir_requested.emit(root_str)

    def _on_delete_selected_project(self) -> None:
        proj = self.selected_project()
        if proj is None:
            QMessageBox.information(self, "提示", "请先选择要删除的台账记录。")
            return
        ans = QMessageBox.question(
            self,
            "确认删除台账记录",
            f"确定从本地数据库中删除项目台账「{proj.project_name}」及其报价快照吗？\n\n"
            f"说明：此操作仅删除数据库索引记录，绝不会删除您的图纸、BOM 或 {COMPANION_DOCS_DIRNAME} 文件夹。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._db.delete_project(proj.id)
        self.refresh_projects()
        self.run_history_search()

    # ------------------------------------------------------------------
    # Tab 2: Cross-Project Historical Process Search & Reuse
    # ------------------------------------------------------------------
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
            item.setBackground(QBrush())
            item.setForeground(QColor(p.text_muted))

    def _restyle_history_rows(self) -> None:
        for r in range(self.history_table.rowCount()):
            st_item = self.history_table.item(r, 5)
            if st_item is not None:
                self._apply_status_cell_style(st_item, st_item.text())

    def run_history_search(self) -> None:
        kw = self.hist_search_edit.text().strip()
        mat = self.hist_material_edit.text().strip()
        reviewed_only = self.chk_reviewed_only.isChecked()
        target_wt = (
            self._target_part.effective_weight_kg
            if (self._target_part is not None and self._target_part.effective_weight_kg > 0)
            else None
        )

        self._matches = self._db.search_similar_parts(
            query=kw,
            material=mat,
            target_weight_kg=target_wt,
            reviewed_only=reviewed_only,
            limit=100,
        )
        self.lbl_hist_count.setText(f"历史工艺匹配结果：{len(self._matches)} 条")
        self.history_table.setRowCount(len(self._matches))

        for r, m in enumerate(self._matches):
            vals = [
                m.source_project_name,
                m.drawing_no,
                m.part_name,
                m.material,
                f"{m.net_weight_kg:.3f}",
                m.review_status,
                m.route_summary,
                f"{m.total_hours:.2f}",
                f"{m.unit_cost:,.2f}",
                f"{m.match_score:.1f}",
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (4, 7, 8, 9):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                elif c == 5:
                    self._apply_status_cell_style(item, m.review_status)
                self.history_table.setItem(r, c, item)

        if self._matches:
            self.history_table.selectRow(0)
            self._populate_preview_steps()
        else:
            self.preview_steps_table.setRowCount(0)
            self.lbl_preview_title.setText("选中历史零件工序明细预览（无匹配项）")
        self.btn_apply_history.setEnabled(
            self._target_part is not None and bool(self._matches)
        )

    def selected_history_match(self) -> Optional[HistoricalPartMatch]:
        row = self.history_table.currentRow()
        if 0 <= row < len(self._matches):
            return self._matches[row]
        return None

    def _populate_preview_steps(self) -> None:
        m = self.selected_history_match()
        if m is None:
            self.preview_steps_table.setRowCount(0)
            self.lbl_preview_title.setText("选中历史零件工序明细预览")
            return

        note_hint = f" | 复审备注：{m.reviewer_note}" if m.reviewer_note else ""
        self.lbl_preview_title.setText(
            f"来源：{m.source_project_name} / {m.drawing_no} {m.part_name}（共 {len(m.process_steps)} 道工序）{note_hint}"
        )
        p = self._palette
        self.preview_steps_table.setRowCount(len(m.process_steps))
        for r, st in enumerate(m.process_steps):
            equip_txt = f"[{st.equipment_code}] {st.equipment}" if st.equipment_code else st.equipment
            vals = [
                str(st.step_no),
                st.name,
                st.workcenter,
                equip_txt,
                f"{st.setup_minutes:.1f}" if st.step_type == "inhouse" else "0.0",
                f"{st.run_minutes_per_unit:.1f}" if st.step_type == "inhouse" else "0.0",
                st.description,
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (0, 4, 5):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if st.step_type == "subcontract_ht":
                    item.setBackground(QColor(p.subcontract_ht_bg))
                elif st.step_type == "subcontract_sf":
                    item.setBackground(QColor(p.subcontract_sf_bg))
                self.preview_steps_table.setItem(r, c, item)

    def _on_apply_history_clicked(self) -> None:
        if self._target_part is None:
            QMessageBox.information(self, "未选中目标零件", "请先在主窗口「1. 零件复审工作台」中选中一个目标零件。")
            return
        m = self.selected_history_match()
        if m is None or not m.process_steps:
            QMessageBox.information(self, "未选择历史工艺", "请先在列表中选择一条含工序的历史工艺记录。")
            return
        source_label = f"{m.source_project_name} / {m.drawing_no} {m.part_name}"
        self.apply_history_steps_requested.emit(
            self._target_part.drawing_no,
            [s.model_copy(deep=True) for s in m.process_steps],
            m.reviewer_note,
            self.chk_include_note.isChecked(),
            source_label,
        )
