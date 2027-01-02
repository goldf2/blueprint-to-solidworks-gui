"""Main PySide6 workbench window for manufacturing process review, cost quoting, and production scheduling."""

from __future__ import annotations

import datetime
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Collection, Dict, List, Optional, Tuple

import shiboken6
from PySide6.QtCore import QPoint, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import mfg_quote
from mfg_quote import (
    CONFIG_DIR,
    DEFAULT_Z25_BLUEPRINTS_DIR,
    DEFAULT_Z25_BOM_XLSX,
    DEFAULT_Z25_SPECS_DIR,
    __version__,
    ensure_writable_config_dir,
)
from mfg_quote.database import (
    ProcessDatabase,
    canonical_project_key,
    parse_iso_timestamp,
)
from mfg_quote.engine import analyze_project
from mfg_quote.gui.all_steps_table import AllStepsTableWidget
from mfg_quote.gui.bom_quote_panel import BomComponentQuotePanel
from mfg_quote.gui.charts import CostAnalysisChartsWidget, ScheduleChartsWidget
from mfg_quote.gui.costing_scheme_dialog import CostingSchemeCompareDialog, make_scheme_id
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.image_viewer import (
    SAFE_BLUEPRINT_EXTS as _SAFE_BLUEPRINT_EXTS,
    is_safe_blueprint_file as _is_safe_blueprint_file,
)
from mfg_quote.gui.part_review_panel import PartReviewPanel
from mfg_quote.gui.project_library_dialog import ProjectLibraryDialog
from mfg_quote.gui.rate_settings import RateSettingsWidget
from mfg_quote.gui.styles import (
    THEME_ORDER,
    THEMES,
    ThemePalette,
    get_theme_palette,
    get_theme_qss,
)
from mfg_quote.gui.ui_prefs import UiPrefs, load_ui_prefs, save_ui_prefs
from mfg_quote.gui.update_dialog import (
    UpdateCheckWorker,
    UpdateDialog,
    retire_update_worker,
)
from mfg_quote.updater import QuoteUpdateInfo, normalize_version
from mfg_quote.ingestor import (
    audit_bom,
    default_z25_purchased_items,
    import_reviewed_workbook_with_catalog,
    load_part_reviews,
    load_parts_from_sidecar_dir,
    load_purchased_bom,
    load_z25_bom_excel,
    merge_json_specs,
    save_part_reviews,
)
from mfg_quote.models import (
    AuditFinding,
    CostingScheme,
    PartItem,
    PartReviewOverride,
    ProcessStep,
    ProjectAnalysisResult,
    PurchasedItem,
    ShopRatesConfig,
)
from mfg_quote.workspace_docs import (
    COMPANION_DOCS_DIRNAME,
    MANIFEST_FILENAME,
    companion_docs_dir,
    discover_project_in_folder,
    load_companion_docs,
    resolve_drawing_root_dir,
    sync_companion_docs,
)

def open_path_in_os(path: Path | str) -> None:
    """Open a local file or directory using the platform's default application."""
    if isinstance(path, str) and not path.strip():
        raise ValueError("Path must not be empty or whitespace.")
    raw = str(path)
    if not raw or "\x00" in raw:
        raise ValueError("Path must not be empty or contain NUL characters.")
    target = Path(path)
    if "\x00" in str(target):
        raise ValueError("Path must not contain NUL characters.")
    if sys.platform == "win32":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(
            ["open", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        subprocess.Popen(
            ["xdg-open", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


_RATE_PROFILE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("车间实务工种费率", "workshop"),
    ("工厂内部平价 ¥40/h", "flat40"),
    ("一线外协高配费率", "high_tier"),
)

_EMBEDDED_COLLIDING_SHORTCUTS = frozenset(
    {"ctrl+q", "ctrl+,", "ctrl+o", "ctrl+e", "ctrl+n", "ctrl+b"}
)

_EMBEDDED_THEME_MAP: Dict[str, str] = {
    "dark_cad": "dark_cad",
    "solidworks_light": "solidworks_light",
    "graphite_pro": "graphite_pro",
    "blueprint_slate": "blueprint_slate",
}

logger = logging.getLogger(__name__)

_REVIEWED_WORKBOOK_SHEETS = frozenset({"逐件工艺与成本明细", "全工序明细表"})


def _companion_manifest_matches_bom(
    manifest: Optional[dict],
    drawing_root: Optional[Path],
    bom_path: Path,
) -> bool:
    """Ensure companion docs in a shared folder actually belong to bom_path (prevents cross-project leakage)."""
    if not manifest or drawing_root is None:
        return True
    try:
        bom_resolved = bom_path.resolve()
    except OSError:
        return True

    rel = str(manifest.get("bom_relpath") or "").strip()
    if rel:
        try:
            rel_cand = (drawing_root.resolve() / rel).resolve()
            if rel_cand == bom_resolved:
                return True
            if rel_cand.is_file() and rel_cand != bom_resolved:
                return False
        except OSError:
            pass

    raw_bom = str(manifest.get("bom_path") or "").strip()
    if raw_bom:
        try:
            raw_p = Path(raw_bom)
            if raw_p.resolve() == bom_resolved:
                return True
            if not rel and raw_p.name.lower() == bom_path.name.lower():
                return True
            return False
        except OSError:
            return False
    return True


def _is_legacy_z25_bom(bom_path: Path) -> bool:
    try:
        if bom_path.resolve() == DEFAULT_Z25_BOM_XLSX.resolve():
            return True
    except OSError:
        pass
    return bom_path.stem.strip().upper() == "Z25-20"


def _validate_local_project_path(
    raw_str: str,
    *,
    expect_file: bool,
    required_suffix: Optional[str] = None,
) -> Path:
    """Validate a local project file/dir path (blocking UNC, NUL, and symlink escapes before stat)."""
    raw = str(raw_str or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"路径为空或包含非法字符: {raw_str!r}")
    if raw.startswith(("\\\\", "//", "\\/", "/\\")):
        raise ValueError(f"拒绝访问网络 UNC 路径: {raw}")
    p = Path(raw)
    if p.drive.startswith(("\\\\", "//")):
        raise ValueError(f"拒绝访问网络驱动器路径: {raw}")
    if required_suffix is not None and p.suffix.lower() != required_suffix.lower():
        raise ValueError(f"文件扩展名无效（需为 {required_suffix}）: {raw}")
    exists_ok = p.is_file() if expect_file else p.is_dir()
    if not exists_ok:
        raise FileNotFoundError(f"本地路径不存在: {p}")
    resolved = p.resolve()
    resolved_str = str(resolved)
    if (
        not resolved_str
        or resolved_str.startswith(("\\\\", "//", "\\/", "/\\"))
        or resolved.drive.startswith(("\\\\", "//"))
    ):
        raise ValueError(f"拒绝访问解析指向网络路径的链接: {raw}")
    if required_suffix is not None and resolved.suffix.lower() != required_suffix.lower():
        raise ValueError(f"链接目标扩展名无效（需为 {required_suffix}）: {resolved}")
    resolved_ok = resolved.is_file() if expect_file else resolved.is_dir()
    if not resolved_ok:
        raise FileNotFoundError(f"解析后的本地目标不存在: {resolved}")
    return resolved


class _NumericItem(QTableWidgetItem):
    """QTableWidgetItem supporting proper numeric sorting when column sorting is enabled."""

    def __init__(self, text: str, sort_value: float) -> None:
        super().__init__(text)
        self._sort_value = sort_value
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _NumericItem):
            return self._sort_value < other._sort_value
        return super().__lt__(other)


class ExportWorker(QThread):
    """Non-blocking background worker executing the full deliverable export bundle."""

    progress = Signal(int, str)
    finished_ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, result: ProjectAnalysisResult, out_dir: Path) -> None:
        super().__init__()
        self._result = result.model_copy(deep=True)
        self._out_dir = out_dir

    def run(self) -> None:
        try:
            from mfg_quote.exporters import (
                export_customer_quote,
                export_master_workbook,
                export_process_cards,
            )

            self._out_dir.mkdir(parents=True, exist_ok=True)
            self.progress.emit(15, "正在导出 8 工作表工艺与成本总表 Excel...")
            master_xlsx = export_master_workbook(
                self._result,
                self._out_dir / "Z25-20_工艺成本与排程总表.xlsx",
            )

            self.progress.emit(55, "正在生成全部零件 GB/T 工艺过程卡 (MD + HTML)...")
            md_files, process_html = export_process_cards(self._result, self._out_dir)

            self.progress.emit(85, "正在生成客户商务报价单 (HTML + Excel)...")
            quote_html, quote_xlsx = export_customer_quote(
                self._result,
                self._out_dir / "Z25-20_客户报价单.html",
                self._out_dir / "Z25-20_客户报价单.xlsx",
            )

            self.progress.emit(100, "全部文件导出完成")
            self.finished_ok.emit({
                "out_dir": str(self._out_dir),
                "master_xlsx": str(master_xlsx),
                "md_count": len(md_files),
                "process_html": str(process_html),
                "quote_html": str(quote_html),
                "quote_xlsx": str(quote_xlsx),
            })
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class MainWindow(QMainWindow):
    """Manufacturing Process Review, Cost Quotation & Production Scheduling Workbench."""

    shell_section_requested = Signal(str)
    shell_status_text_changed = Signal(str)
    recalc_sync_requested = Signal()

    def __init__(
        self,
        config_dir: Optional[Path] = None,
        auto_load_default: bool = True,
        embedded: bool = False,
        initial_theme_id: Optional[str] = None,
    ) -> None:
        super().__init__()
        self._embedded: bool = bool(embedded)
        self._shell_chrome_compact: bool = False
        self._shell_section: str = "process"
        self._external_mode: bool = False
        self._external_source_label: str = ""
        self._shutdown_done: bool = False

        if self._embedded:
            auto_load_default = False
            self.setWindowFlags(Qt.WindowType.Widget)

        self.setWindowTitle(
            f"制造工艺与 BOM 组件报价工作台 v{__version__} — MfgProcessQuoteStudio"
        )
        self.resize(1540, 920)
        self.setAcceptDrops(True)

        self.config_dir = config_dir if config_dir is not None else mfg_quote.CONFIG_DIR
        ensure_writable_config_dir(self.config_dir)
        self._ui_prefs: UiPrefs = load_ui_prefs(self.config_dir)
        if initial_theme_id is not None:
            mapped_init = _EMBEDDED_THEME_MAP.get(str(initial_theme_id).strip(), self._ui_prefs.theme)
            self._theme_palette: ThemePalette = get_theme_palette(mapped_init)
        else:
            self._theme_palette: ThemePalette = get_theme_palette(self._ui_prefs.theme)
        self._applied_theme_id: Optional[str] = None
        self._theme_actions: Dict[str, QAction] = {}
        self._last_log_height: int = 150

        self.bom_path: Optional[Path] = None
        self.specs_dir: Optional[Path] = None
        if self._embedded:
            self.blueprints_dir: Optional[Path] = None
            self.drawing_root_dir: Optional[Path] = None
            self.project_key: str = ""
            self.project_name: str = ""
            self.export_dir: Path = mfg_quote.APP_ROOT / "exports"
        else:
            self.blueprints_dir = DEFAULT_Z25_BLUEPRINTS_DIR
            self.drawing_root_dir = None
            self.project_key = ""
            self.project_name = "板式送料机 Z25-20"
            self.export_dir = self._resolve_initial_export_dir()

        self._sync_companion_docs: bool = self._ui_prefs.sync_drawing_folder_docs
        self.last_companion_docs_dir: Optional[Path] = None
        self.last_project_id: Optional[int] = None
        self._legacy_global_reviews: Dict[str, PartReviewOverride] = {}
        self._legacy_reviews_migrated: bool = False
        self._project_library_dialog: Optional[ProjectLibraryDialog] = None

        self.db, startup_db_note = self._init_startup_database()

        self._raw_parts: List[PartItem] = []
        self._purchased_items: List[PurchasedItem] = []
        self._audit_findings: List[AuditFinding] = []
        self._part_reviews: Dict[str, PartReviewOverride] = {}
        self._reviews_dirty: bool = False
        self._rates: ShopRatesConfig = ShopRatesConfig.workshop_standard_rates()
        self.result: Optional[ProjectAnalysisResult] = None

        self._selected_drawing_no: Optional[str] = None
        self._checked_drawing_nos: set[str] = set()
        self._costing_schemes: List[CostingScheme] = [
            CostingScheme(scheme_id="default", name="默认全套方案")
        ]
        self._active_scheme_id: str = "default"
        self._syncing_cost_scheme: bool = False
        self._process_only_mode: bool = False
        self._skipped_unanalyzed_count: int = 0
        self._updating_parts_table = False
        self._updating_purchased_table = False
        self._syncing_rate_profile = False
        self._syncing_quick_rates = False
        self._cost_chart_dirty = False
        self._schedule_chart_dirty = False
        self._all_steps_dirty = False
        self._recalc_synced_this_click: bool = False
        self._export_worker: Optional[ExportWorker] = None
        self._update_check_worker: Optional[UpdateCheckWorker] = None
        self._last_update_check_result: Optional[dict] = None
        self._auto_update_timer = QTimer(self)
        self._auto_update_timer.setSingleShot(True)
        self._auto_update_timer.timeout.connect(self._start_silent_update_check)
        self._recalc_feedback_timer = QTimer(self)
        self._recalc_feedback_timer.setSingleShot(True)
        self._recalc_feedback_timer.timeout.connect(self._restore_recalc_button_label)

        self._build_actions()
        self._build_menu_bar()
        if self._embedded:
            self.menuBar().setVisible(False)
        self._build_toolbar()
        self._build_central_ui()
        self._build_statusbar()
        self._load_persisted_configs()
        if self._embedded:
            self._configure_embedded_shortcuts()

        self._ensure_app_stylesheet(self._theme_palette.id)
        self._refresh_theme_icons()
        self._applied_theme_id = self._theme_palette.id
        self.set_kpi_strip_visible(self._ui_prefs.show_kpi_strip, save=False)
        self.set_log_drawer_visible(self._ui_prefs.show_log_drawer, save=False)
        self._refresh_status_pills()
        self.append_log(f"工作台已启动（v{__version__}，主题：{self._theme_palette.label}，数据库：{self.db.db_path.name}）")
        if startup_db_note:
            self.append_log(startup_db_note)

        if auto_load_default and DEFAULT_Z25_BOM_XLSX.exists():
            self._on_load_z25_clicked()

        if self._should_auto_check_updates():
            self._auto_update_timer.start(3000)

    def _configure_embedded_shortcuts(self) -> None:
        """Scope embedded shortcuts to this widget subtree and clear collisions with host bp2sw."""
        for act in self.findChildren(QAction):
            act.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            seq_str = act.shortcut().toString().strip().lower()
            if seq_str in _EMBEDDED_COLLIDING_SHORTCUTS:
                act.setShortcut(QKeySequence())

    def _init_startup_database(self) -> tuple[ProcessDatabase, str]:
        """Open configured active_db_path if valid and existing, else fall back cleanly to config_dir/mfg_quote.db."""
        default_db_path = self.config_dir / "mfg_quote.db"
        raw_custom = self._ui_prefs.active_db_path.strip()
        if raw_custom:
            custom_path = Path(raw_custom)
            try:
                db = ProcessDatabase.open_existing_database(custom_path)
                return db, ""
            except (ValueError, OSError) as exc:
                self._ui_prefs.active_db_path = ""
                note = (
                    f"[提示] 上次配置的设备零件数据库不可用（{custom_path}：{exc}），"
                    f"已自动回退到默认数据库：{default_db_path}"
                )
                return ProcessDatabase(default_db_path), note
        return ProcessDatabase(default_db_path), ""

    @staticmethod
    def _resolve_initial_export_dir() -> Path:
        default_dir = mfg_quote.DEFAULT_Z25_EXPORT_DIR
        if os.environ.get("MFG_QUOTE_EXPORT_DIR", "").strip():
            return default_dir
        if default_dir.exists() or default_dir.parent.exists():
            return default_dir
        return mfg_quote.APP_ROOT / "exports"

    # ------------------------------------------------------------------
    # Actions, MenuBar & Streamlined 3-Group ToolBar
    # ------------------------------------------------------------------
    def _build_actions(self) -> None:
        # File actions
        self.act_load_z25 = QAction("载入 Z25-20 项目", self)
        self.act_load_z25.setShortcut(QKeySequence("Ctrl+Shift+L"))
        self.act_load_z25.triggered.connect(self._on_load_z25_clicked)

        self.act_open_bom = QAction("打开自定义 BOM", self)
        self.act_open_bom.setShortcut(QKeySequence("Ctrl+O"))
        self.act_open_bom.triggered.connect(self._on_open_custom_bom)

        self.act_open_drawing_folder = QAction("打开图纸目录（含工艺文档）...", self)
        self.act_open_drawing_folder.triggered.connect(self._on_open_drawing_folder)

        self.act_open_sidecar_folder = QAction("导入 SW 伴生图纸目录 (.bp2sw.json)...", self)
        self.act_open_sidecar_folder.triggered.connect(self._on_open_sidecar_folder)

        self.act_select_specs = QAction("选择规格目录", self)
        self.act_select_specs.triggered.connect(self._on_select_specs_dir)

        self.act_import_reviewed = QAction("导入已复审 Excel 汇总总成本", self)
        self.act_import_reviewed.triggered.connect(self._on_import_reviewed_excel_clicked)

        self.act_project_library = QAction("项目台账与历史工艺库...", self)
        self.act_project_library.setShortcut(QKeySequence("Ctrl+P"))
        self.act_project_library.triggered.connect(lambda: self.open_project_library(tab_index=0))

        self.act_save_snapshot = QAction("保存当前报价快照...", self)
        self.act_save_snapshot.triggered.connect(self._on_save_snapshot_prompt)

        # Equipment-and-Parts Database lifecycle actions
        self.act_db_new = QAction("新建设备零件数据库...", self)
        self.act_db_new.triggered.connect(self._on_db_create_clicked)

        self.act_db_open = QAction("打开/切换数据库...", self)
        self.act_db_open.triggered.connect(self._on_db_open_clicked)

        self.act_db_import = QAction("导入合并数据库 (.db/.json)...", self)
        self.act_db_import.triggered.connect(self._on_db_import_clicked)

        self.act_db_export = QAction("导出/备份数据库 (.db/.json)...", self)
        self.act_db_export.triggered.connect(self._on_db_export_clicked)

        self.act_db_save = QAction("保存当前数据库", self)
        self.act_db_save.triggered.connect(self._on_db_save_clicked)

        self.act_save_reviews = QAction("保存全部复审与参数", self)
        self.act_save_reviews.setShortcut(QKeySequence("Ctrl+S"))
        self.act_save_reviews.triggered.connect(self._on_save_all_reviews_clicked)

        self.act_exp_master = QAction("导出 8 表总表 Excel", self)
        self.act_exp_master.setShortcut(QKeySequence("Ctrl+E"))
        self.act_exp_master.triggered.connect(self._on_export_master_excel)

        self.act_exp_cards = QAction("导出工艺过程卡", self)
        self.act_exp_cards.triggered.connect(self._on_export_process_cards)

        self.act_exp_quote = QAction("导出客户报价单", self)
        self.act_exp_quote.triggered.connect(self._on_export_customer_quote)

        self.act_exp_all = QAction("一键全部导出", self)
        self.act_exp_all.triggered.connect(self._on_export_all_clicked)

        self.act_batch_exp_folder = QAction("批量导出工艺明细 (文件夹)", self)
        self.act_batch_exp_folder.triggered.connect(self._on_batch_export_folder_clicked)

        self.act_batch_exp_zip = QAction("批量下载工艺明细 (.ZIP)", self)
        self.act_batch_exp_zip.triggered.connect(self._on_batch_export_zip_clicked)

        self.act_exp_printable_cards = QAction("导出供打印工艺卡 (.PDF/.HTML)", self)
        self.act_exp_printable_cards.triggered.connect(self._on_export_printable_cards_clicked)

        self.act_batch_imp_details = QAction("批量导入工艺明细", self)
        self.act_batch_imp_details.triggered.connect(self._on_batch_import_clicked)

        self.act_toggle_process_only = QAction("仅看加工工艺", self)
        self.act_toggle_process_only.setCheckable(True)
        self.act_toggle_process_only.setChecked(False)
        self.act_toggle_process_only.toggled.connect(self.set_process_only_mode)

        self.act_open_export_dir = QAction("打开导出文件夹", self)
        self.act_open_export_dir.triggered.connect(self._on_open_export_dir)

        self.act_exit = QAction("退出", self)
        self.act_exit.setShortcut(QKeySequence("Ctrl+Q"))
        self.act_exit.triggered.connect(self.close)

        # Review actions
        self.act_review_confirm_next = QAction("确认当前件已复审并下一件", self)
        self.act_review_confirm_next.setShortcut(QKeySequence("Ctrl+Return"))
        self.act_review_confirm_next.triggered.connect(self._on_menu_confirm_next)

        self.act_review_flag = QAction("标记当前件存疑待核", self)
        self.act_review_flag.triggered.connect(self._on_menu_flag_current)

        self.act_review_reset = QAction("重置当前件调参", self)
        self.act_review_reset.triggered.connect(self._on_menu_reset_current)

        self.act_review_jump_next = QAction("定位下一个待复审零件", self)
        self.act_review_jump_next.triggered.connect(self.jump_to_next_unreviewed)

        # View actions
        self.act_toggle_kpi = QAction("显示顶部指标条", self)
        self.act_toggle_kpi.setCheckable(True)
        self.act_toggle_kpi.setChecked(self._ui_prefs.show_kpi_strip)
        self.act_toggle_kpi.toggled.connect(lambda checked: self.set_kpi_strip_visible(checked, save=True))

        self.act_toggle_log = QAction("显示底部操作日志抽屉", self)
        self.act_toggle_log.setCheckable(True)
        self.act_toggle_log.setChecked(self._ui_prefs.show_log_drawer)
        self.act_toggle_log.toggled.connect(lambda checked: self.set_log_drawer_visible(checked, save=True))

        # Tool actions
        self.act_preset_center = QAction("基础参数预置中心", self)
        self.act_preset_center.setShortcut(QKeySequence("Ctrl+,"))
        self.act_preset_center.triggered.connect(lambda: self._navigate_to_tab(2))

        self.act_recalc = QAction("重新计算", self)
        self.act_recalc.setShortcut(QKeySequence("F5"))
        self.act_recalc.triggered.connect(self._on_recalc_clicked)

        self.act_sync_companion_docs = QAction(
            f"保存时自动同步到图纸目录 {COMPANION_DOCS_DIRNAME}", self
        )
        self.act_sync_companion_docs.setCheckable(True)
        self.act_sync_companion_docs.setChecked(self._sync_companion_docs)
        self.act_sync_companion_docs.toggled.connect(
            lambda checked: self.set_sync_companion_docs(checked, save=True)
        )

        self.act_sync_companion_now = QAction("立即同步工艺文档到图纸目录", self)
        self.act_sync_companion_now.triggered.connect(self._on_sync_companion_docs_now)

        self.act_reuse_history = QAction("跨项目历史工艺复用...", self)
        self.act_reuse_history.triggered.connect(self._on_reuse_history_menu)

        self.act_export_bundle = QAction("导出基础参数包", self)
        self.act_export_bundle.triggered.connect(self._on_export_bundle_triggered)

        self.act_import_bundle = QAction("导入基础参数包", self)
        self.act_import_bundle.triggered.connect(self._on_import_bundle_triggered)

        # Help actions
        self.act_check_updates = QAction("检查更新...", self)
        self.act_check_updates.triggered.connect(self._show_update_dialog)

        self.act_about = QAction("关于", self)
        self.act_about.triggered.connect(self._show_about_dialog)

    def _build_menu_bar(self) -> None:
        mb = self.menuBar()
        mb.clear()

        # 文件(&F)
        m_file = mb.addMenu("文件(&F)")
        m_file.addAction(self.act_load_z25)
        m_file.addAction(self.act_open_bom)
        m_file.addAction(self.act_open_drawing_folder)
        m_file.addAction(self.act_open_sidecar_folder)
        m_file.addAction(self.act_select_specs)
        m_file.addAction(self.act_import_reviewed)
        m_file.addAction(self.act_batch_imp_details)
        m_file.addSeparator()
        m_file.addAction(self.act_project_library)
        m_file.addAction(self.act_save_snapshot)
        self.menu_database = m_file.addMenu("设备零件数据库")
        self.menu_database.addAction(self.act_db_new)
        self.menu_database.addAction(self.act_db_open)
        self.menu_database.addAction(self.act_db_import)
        self.menu_database.addAction(self.act_db_export)
        self.menu_database.addSeparator()
        self.menu_database.addAction(self.act_db_save)
        m_file.addSeparator()
        m_file.addAction(self.act_save_reviews)
        m_file.addAction(self.act_exp_master)
        m_file.addAction(self.act_exp_cards)
        m_file.addAction(self.act_exp_printable_cards)
        m_file.addAction(self.act_batch_exp_folder)
        m_file.addAction(self.act_batch_exp_zip)
        m_file.addAction(self.act_exp_quote)
        m_file.addAction(self.act_exp_all)
        m_file.addAction(self.act_open_export_dir)
        m_file.addSeparator()
        m_file.addAction(self.act_exit)

        # 复审(&R)
        m_review = mb.addMenu("复审(&R)")
        m_review.addAction(self.act_review_confirm_next)
        m_review.addAction(self.act_review_flag)
        m_review.addAction(self.act_review_reset)
        m_review.addAction(self.act_review_jump_next)

        # 视图(&V)
        m_view = mb.addMenu("视图(&V)")
        m_view.addAction(self.act_toggle_kpi)
        m_view.addAction(self.act_toggle_log)
        m_view.addAction(self.act_toggle_process_only)
        m_view.addSeparator()

        self.menu_theme = m_view.addMenu("界面主题")
        self._theme_action_group = QActionGroup(self)
        self._theme_action_group.setExclusive(True)
        self._theme_actions = {}
        for tid in THEME_ORDER:
            act_t = QAction(THEMES[tid].label, self)
            act_t.setCheckable(True)
            act_t.setChecked(tid == self._theme_palette.id)
            act_t.triggered.connect(
                lambda checked=False, _tid=tid: self.apply_theme(_tid, save=True) if checked else None
            )
            self._theme_action_group.addAction(act_t)
            self.menu_theme.addAction(act_t)
            self._theme_actions[tid] = act_t

        # 工具(&L)
        m_tools = mb.addMenu("工具(&L)")
        m_tools.addAction(self.act_preset_center)
        m_tools.addAction(self.act_recalc)
        m_tools.addSeparator()
        m_tools.addAction(self.act_sync_companion_docs)
        m_tools.addAction(self.act_sync_companion_now)
        m_tools.addAction(self.act_reuse_history)
        m_tools.addSeparator()
        m_tools.addAction(self.act_export_bundle)
        m_tools.addAction(self.act_import_bundle)

        # 帮助(&H)
        m_help = mb.addMenu("帮助(&H)")
        if not self._embedded:
            m_help.addAction(self.act_check_updates)
            m_help.addSeparator()
        m_help.addAction(self.act_about)

    def _build_toolbar(self) -> None:
        tb = QToolBar("主工具栏", self)
        tb.setObjectName("mainToolBar")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        self.main_toolbar = tb

        # Group 1 (Left): Import Split-Button + Project Library Button
        import_menu = QMenu(tb)
        import_menu.addAction(self.act_load_z25)
        import_menu.addAction(self.act_open_bom)
        import_menu.addAction(self.act_open_drawing_folder)
        if not self._embedded:
            import_menu.addAction(self.act_open_sidecar_folder)
        import_menu.addAction(self.act_select_specs)
        import_menu.addSeparator()
        import_menu.addAction(self.act_import_reviewed)
        import_menu.addAction(self.act_batch_imp_details)

        self.btn_import_menu = QToolButton(tb)
        self.btn_import_menu.setText("导入")
        self.btn_import_menu.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_import_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_import_menu.setIconSize(QSize(15, 15))
        self.btn_import_menu.setFixedHeight(32)
        self.btn_import_menu.setMenu(import_menu)
        self.btn_import_menu.setToolTip("点击打开自定义 BOM Excel，或展开载入 Z25-20 / 图纸目录 / 规格目录 / 已复审 Excel")
        self.btn_import_menu.clicked.connect(self._on_open_custom_bom)
        self._act_btn_import_menu = tb.addWidget(self.btn_import_menu)

        self.btn_project_library = QPushButton("项目库", tb)
        self.btn_project_library.setIconSize(QSize(15, 15))
        self.btn_project_library.setFixedHeight(32)
        self.btn_project_library.setToolTip("打开设备零件数据库：多项目台账、报价快照、跨项目历史工艺复用及数据库导入/导出 (Ctrl+P)")
        self.btn_project_library.clicked.connect(self.act_project_library.trigger)
        self._act_btn_project_library = tb.addWidget(self.btn_project_library)

        self._act_tb_sep1 = tb.addSeparator()

        # Group 2 (Center-Left): Core Actions
        self.btn_save_reviews = QPushButton("保存复审", tb)
        self.btn_save_reviews.setObjectName("accentBtn")
        self.btn_save_reviews.setIconSize(QSize(15, 15))
        self.btn_save_reviews.setFixedHeight(32)
        self.btn_save_reviews.setToolTip("保存全部人工复审调参及 5 套基础参数预置库 (Ctrl+S)")
        self.btn_save_reviews.clicked.connect(self.act_save_reviews.trigger)
        self._act_btn_save_reviews = tb.addWidget(self.btn_save_reviews)

        self.btn_recalc = QPushButton("重新计算", tb)
        self.btn_recalc.setIconSize(QSize(15, 15))
        self.btn_recalc.setFixedHeight(32)
        self.btn_recalc.setToolTip("刷新基础参数、同步已识图零件与复审调参，并重新核算工艺工时与成本 (F5)")
        self.btn_recalc.clicked.connect(self.act_recalc.trigger)
        self._act_btn_recalc = tb.addWidget(self.btn_recalc)

        export_menu = QMenu(tb)
        export_menu.addAction(self.act_exp_master)
        export_menu.addAction(self.act_exp_cards)
        export_menu.addAction(self.act_exp_printable_cards)
        export_menu.addAction(self.act_batch_exp_folder)
        export_menu.addAction(self.act_batch_exp_zip)
        export_menu.addAction(self.act_exp_quote)
        export_menu.addSeparator()
        export_menu.addAction(self.act_open_export_dir)

        self.btn_export_menu = QToolButton(tb)
        self.btn_export_menu.setObjectName("successBtn")
        self.btn_export_menu.setText("一键导出")
        self.btn_export_menu.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_export_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_export_menu.setIconSize(QSize(15, 15))
        self.btn_export_menu.setFixedHeight(32)
        self.btn_export_menu.setMenu(export_menu)
        self.btn_export_menu.setToolTip("点击一键导出全部文件，或展开单项导出 8 表总表/工艺卡/客户报价单")
        self.btn_export_menu.clicked.connect(self.act_exp_all.trigger)
        self._act_btn_export_menu = tb.addWidget(self.btn_export_menu)

        # Expanding Spacer
        spacer = QWidget(tb)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._act_spacer_left = tb.addWidget(spacer)

        # Group 3 (Right): Compact Quote Summary Label + Costing Scheme Switcher + Rate Profile Combo + Presets + Theme Quick Menu
        self.lbl_quote_toolbar_summary = QLabel("", tb)
        self.lbl_quote_toolbar_summary.setObjectName("mutedLabel")
        self.lbl_quote_toolbar_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_quote_toolbar_summary.setMinimumWidth(0)
        self.lbl_quote_toolbar_summary.setMaximumWidth(520)
        self.lbl_quote_toolbar_summary.setContentsMargins(2, 0, 8, 0)
        self._act_lbl_quote_toolbar_summary = tb.addWidget(self.lbl_quote_toolbar_summary)
        self._act_lbl_quote_toolbar_summary.setVisible(False)

        self.lbl_cost_scheme = QLabel("报价方案:", tb)
        self.lbl_cost_scheme.setObjectName("mutedLabel")
        self.lbl_cost_scheme.setContentsMargins(0, 0, 4, 0)
        self._act_lbl_cost_scheme = tb.addWidget(self.lbl_cost_scheme)

        self.cb_cost_scheme = QComboBox(tb)
        self.cb_cost_scheme.setFixedHeight(32)
        self.cb_cost_scheme.setFixedWidth(212)
        self.cb_cost_scheme.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cb_cost_scheme.setToolTip("切换当前项目报价方案（按不同 BOM 组件/零件计入范围实时重算）")
        self.cb_cost_scheme.addItem("默认全套方案 (0/0)", "default")
        self.cb_cost_scheme.currentIndexChanged.connect(self._on_cost_scheme_combo_changed)
        self._act_cb_cost_scheme = tb.addWidget(self.cb_cost_scheme)

        scheme_menu = QMenu(tb)
        self._scheme_menu = scheme_menu
        self._act_scheme_new = scheme_menu.addAction("新建全套方案...")
        self._act_scheme_new.triggered.connect(self._on_scheme_new_full)
        self._act_scheme_dup = scheme_menu.addAction("复制当前方案...")
        self._act_scheme_dup.triggered.connect(self._on_scheme_duplicate_current)
        self._act_scheme_from_checked = scheme_menu.addAction("按当前勾选零件新建方案...")
        self._act_scheme_from_checked.triggered.connect(self._on_scheme_new_from_checked)
        self._act_scheme_from_components = scheme_menu.addAction("按当前计入组件新建方案...")
        self._act_scheme_from_components.triggered.connect(
            lambda: self._on_scheme_new_from_components(
                self.bom_quote_panel.included_module_names()
            )
        )
        self._act_scheme_rename = scheme_menu.addAction("重命名当前方案...")
        self._act_scheme_rename.triggered.connect(self._on_scheme_rename_current)
        self._act_scheme_delete = scheme_menu.addAction("删除当前方案")
        self._act_scheme_delete.setEnabled(False)
        self._act_scheme_delete.triggered.connect(self._on_scheme_delete_current)
        scheme_menu.addSeparator()
        self._act_scheme_compare = scheme_menu.addAction("方案对比与管理...")
        self._act_scheme_compare.triggered.connect(self._open_costing_scheme_dialog)

        self.btn_cost_schemes = QToolButton(tb)
        self.btn_cost_schemes.setText("方案管理")
        self.btn_cost_schemes.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_cost_schemes.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_cost_schemes.setIconSize(QSize(15, 15))
        self.btn_cost_schemes.setFixedHeight(32)
        self.btn_cost_schemes.setMenu(scheme_menu)
        self.btn_cost_schemes.setToolTip("新建、复制、重命名、删除或并排对比不同 BOM 组件/零件报价方案")
        self._act_btn_cost_schemes = tb.addWidget(self.btn_cost_schemes)

        # Quote-mode-only controls (hidden in process & standalone modes)
        self.btn_include_all_quote = QPushButton("全部计入", tb)
        self.btn_include_all_quote.setFixedHeight(32)
        self.btn_include_all_quote.setToolTip("将当前项目全部 BOM 组件与零件重新计入当前方案报价")
        self.btn_include_all_quote.clicked.connect(self._include_all_parts)
        self._act_btn_include_all_quote = tb.addWidget(self.btn_include_all_quote)
        self._act_btn_include_all_quote.setVisible(False)

        spacer_cost = QWidget(tb)
        spacer_cost.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._act_spacer_cost = tb.addWidget(spacer_cost)
        self._act_spacer_cost.setVisible(False)

        self.btn_toggle_quote_aux = QPushButton("辅助栏", tb)
        self.btn_toggle_quote_aux.setCheckable(True)
        self.btn_toggle_quote_aux.setChecked(True)
        self.btn_toggle_quote_aux.setIconSize(QSize(15, 15))
        self.btn_toggle_quote_aux.setFixedHeight(32)
        self.btn_toggle_quote_aux.setToolTip(
            "展开或收起报价页右侧辅助窗口（商务汇总、快捷调参与蓝图快览）"
        )
        self.btn_toggle_quote_aux.toggled.connect(self._on_toggle_quote_aux)
        self._act_btn_toggle_quote_aux = tb.addWidget(self.btn_toggle_quote_aux)
        self._act_btn_toggle_quote_aux.setVisible(False)

        self.btn_save_quote = QPushButton("保存方案", tb)
        self.btn_save_quote.setIconSize(QSize(15, 15))
        self.btn_save_quote.setFixedHeight(32)
        self.btn_save_quote.setToolTip("保存当前报价方案、复审调参及本地项目数据库快照 (Ctrl+S)")
        self.btn_save_quote.clicked.connect(self.act_save_reviews.trigger)
        self._act_btn_save_quote = tb.addWidget(self.btn_save_quote)
        self._act_btn_save_quote.setVisible(False)

        quote_export_menu = QMenu(tb)
        quote_export_menu.addAction(self.act_exp_quote)
        quote_export_menu.addAction(self.act_exp_master)
        quote_export_menu.addAction(self.act_exp_all)
        quote_export_menu.addSeparator()
        quote_export_menu.addAction(self.act_open_export_dir)

        self.btn_quote_export = QToolButton(tb)
        self.btn_quote_export.setObjectName("primaryBtn")
        self.btn_quote_export.setText("导出报价单")
        self.btn_quote_export.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_quote_export.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_quote_export.setIconSize(QSize(15, 15))
        self.btn_quote_export.setFixedHeight(32)
        self.btn_quote_export.setMenu(quote_export_menu)
        self.btn_quote_export.setToolTip("点击导出客户报价单，或展开导出 8 表总表/一键全部导出")
        self.btn_quote_export.clicked.connect(self.act_exp_quote.trigger)
        self._act_btn_quote_export = tb.addWidget(self.btn_quote_export)
        self._act_btn_quote_export.setVisible(False)

        self.cb_rate_profile = QComboBox(tb)
        self.cb_rate_profile.setFixedHeight(32)
        self.cb_rate_profile.setFixedWidth(174)
        self.cb_rate_profile.setToolTip("快速切换工厂基准费率方案并实时重算总报价")
        for label, key in _RATE_PROFILE_OPTIONS:
            self.cb_rate_profile.addItem(label, key)
        self.cb_rate_profile.currentIndexChanged.connect(self._on_toolbar_rate_profile_changed)
        self._act_cb_rate_profile = tb.addWidget(self.cb_rate_profile)

        self.btn_presets = QPushButton("基础参数", tb)
        self.btn_presets.setIconSize(QSize(15, 15))
        self.btn_presets.setFixedHeight(32)
        self.btn_presets.setToolTip("跳转到「3. 基础参数预置中心」(Ctrl+,)")
        self.btn_presets.clicked.connect(self.act_preset_center.trigger)
        self._act_btn_presets = tb.addWidget(self.btn_presets)

        theme_tb_menu = QMenu(tb)
        for tid in THEME_ORDER:
            theme_tb_menu.addAction(self._theme_actions[tid])
        self.btn_theme_menu = QToolButton(tb)
        self.btn_theme_menu.setText("主题")
        self.btn_theme_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_theme_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_theme_menu.setIconSize(QSize(15, 15))
        self.btn_theme_menu.setFixedHeight(32)
        self.btn_theme_menu.setMenu(theme_tb_menu)
        self.btn_theme_menu.setToolTip("快速切换 4 套工业 CAD 界面主题")
        self._act_btn_theme_menu = tb.addWidget(self.btn_theme_menu)

    # ------------------------------------------------------------------
    # Central UI, Compact KPI Strip, Tabs & Collapsible Log Drawer
    # ------------------------------------------------------------------
    def _make_kpi_card(
        self, title: str, value_obj_name: str = "kpiValue"
    ) -> tuple[QFrame, QLabel, QLabel, QLabel]:
        frame = QFrame()
        frame.setObjectName("kpiCard")
        frame.setMinimumWidth(0)
        frame.setMaximumHeight(64)
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(9, 5, 9, 5)
        lay.setSpacing(1)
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

    def _build_central_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(8, 6, 8, 4)
        main_lay.setSpacing(6)

        # Compact Collapsible KPI Strip (6 cards)
        self.kpi_strip = QWidget()
        kpi_row = QHBoxLayout(self.kpi_strip)
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(6)
        c1, self.kpi_quote_title, self.kpi_quote_val, self.kpi_quote_sub = self._make_kpi_card(
            "最终含税总报价", "kpiValueAccent"
        )
        c2, _, self.kpi_self_val, self.kpi_self_sub = self._make_kpi_card(
            "自制件核算总成本", "kpiValue"
        )
        c3, _, self.kpi_pur_val, self.kpi_pur_sub = self._make_kpi_card(
            "外购与标准件成本", "kpiValue"
        )
        self._kpi_card_quote = c1
        self._kpi_card_self = c2
        self._kpi_card_pur = c3
        c4, self.kpi_hours_title, self.kpi_hours_val, self.kpi_hours_sub = self._make_kpi_card(
            "总制造工时", "kpiValue"
        )
        c5, _, self.kpi_review_val, self.kpi_review_sub = self._make_kpi_card(
            "人工复审进度", "kpiValueSuccess"
        )
        c6, _, self.kpi_audit_val, self.kpi_audit_sub = self._make_kpi_card(
            "原表错漏校验", "kpiValueWarn"
        )
        for card in (c1, c2, c3, c4, c5, c6):
            kpi_row.addWidget(card, 1)
        main_lay.addWidget(self.kpi_strip)

        # Compact Summary Bar (shown only in shell-compact "process" section)
        self.compact_summary_bar = QFrame()
        self.compact_summary_bar.setObjectName("compactSummaryBar")
        self.compact_summary_bar.setFixedHeight(30)
        cs_lay = QHBoxLayout(self.compact_summary_bar)
        cs_lay.setContentsMargins(10, 2, 8, 2)
        cs_lay.setSpacing(8)
        self.lbl_compact_summary = QLabel("总工时 0.0 h · 材料 ¥0 · 加工 ¥0 · 复审 0/0")
        self.lbl_compact_summary.setObjectName("mutedLabel")
        self.lbl_compact_summary.setMinimumWidth(0)
        self.lbl_compact_summary.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        cs_lay.addWidget(self.lbl_compact_summary, 1)
        self.btn_goto_cost_analysis = QPushButton("前往报价")
        self.btn_goto_cost_analysis.setProperty("compact", "true")
        self.btn_goto_cost_analysis.setFixedHeight(22)
        self.btn_goto_cost_analysis.setToolTip("切换到报价工作台（BOM 组件打包报价）")
        self.btn_goto_cost_analysis.clicked.connect(self._on_goto_cost_analysis_clicked)
        cs_lay.addWidget(self.btn_goto_cost_analysis, 0)
        self.compact_summary_bar.setVisible(False)
        main_lay.addWidget(self.compact_summary_bar)

        # Vertical Splitter: Main 6-Tab Workspace (Top) + Collapsible Log Drawer (Bottom)
        self.main_v_splitter = QSplitter(Qt.Orientation.Vertical)

        self.tabs = QTabWidget()
        self.tabs.setIconSize(QSize(15, 15))
        self.tabs.tabBar().setUsesScrollButtons(False)
        self.tabs.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.addTab(self._build_tab_parts_review(), "1. 零件工艺与核算")

        self.all_steps_widget = AllStepsTableWidget(palette=self._theme_palette)
        self.all_steps_widget.step_edited.connect(self._on_flat_step_edited)
        self.all_steps_widget.jump_to_part_requested.connect(self._on_jump_to_part_from_tab2)
        self.tabs.addTab(self.all_steps_widget, "2. 全工序明细表")

        self.rate_settings = RateSettingsWidget(
            config_dir=self.config_dir,
            palette=self._theme_palette,
            defer_initial_load=True,
        )
        self.rate_settings.rates_changed.connect(self._on_rates_changed)
        self.tabs.addTab(self.rate_settings, "3. 基础参数预置中心")

        self.tabs.addTab(self._build_tab_cost_validation(), "3. BOM 组件打包报价")
        self.tabs.addTab(self._build_tab_schedule(), "5. 生产排程与交期预测")
        self.tabs.addTab(self._build_tab_purchased(), "4. 外购件与标准件")
        # MRP II production scheduling UI is permanently hidden from user-facing navigation.
        self.tabs.setTabVisible(4, False)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.main_v_splitter.addWidget(self.tabs)

        # Collapsible Bottom Activity Log Drawer
        self.log_drawer = QWidget()
        self.log_drawer.setObjectName("logDrawer")
        self.log_drawer.setMinimumHeight(96)
        log_lay = QVBoxLayout(self.log_drawer)
        log_lay.setContentsMargins(6, 4, 6, 4)
        log_lay.setSpacing(4)

        log_hdr = QHBoxLayout()
        log_hdr.setContentsMargins(0, 0, 0, 0)
        log_hdr.setSpacing(6)
        self.btn_log_toggle = QPushButton("操作与核算日志")
        self.btn_log_toggle.setObjectName("logToggleBtn")
        self.btn_log_toggle.setIconSize(QSize(14, 14))
        self.btn_log_toggle.setFixedHeight(24)
        self.btn_log_toggle.setToolTip("收起底部操作日志抽屉")
        self.btn_log_toggle.clicked.connect(lambda: self.set_log_drawer_visible(False, save=True))
        log_hdr.addWidget(self.btn_log_toggle)
        log_hdr.addStretch(1)

        self.btn_log_clear = QPushButton("清空")
        self.btn_log_clear.setProperty("compact", "true")
        self.btn_log_clear.setIconSize(QSize(13, 13))
        self.btn_log_clear.setFixedHeight(24)
        self.btn_log_clear.clicked.connect(lambda: self.log_view.clear())
        log_hdr.addWidget(self.btn_log_clear)
        log_lay.addLayout(log_hdr)

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("logView")
        self.log_view.setReadOnly(True)
        log_lay.addWidget(self.log_view, 1)

        self.main_v_splitter.addWidget(self.log_drawer)
        self.main_v_splitter.setStretchFactor(0, 1)
        self.main_v_splitter.setStretchFactor(1, 0)
        main_lay.addWidget(self.main_v_splitter, 1)

    def _build_tab_parts_review(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # 3-Pane Horizontal Workbench: Left (Parts Table) + Center/Right (PartReviewPanel)
        self.tab1_splitter = QSplitter(Qt.Orientation.Horizontal)

        # === LEFT PANE (~30% width, min 320px) ===
        left_pane = QWidget()
        left_pane.setMinimumWidth(320)
        left_lay = QVBoxLayout(left_pane)
        left_lay.setContentsMargins(0, 0, 4, 0)
        left_lay.setSpacing(5)

        f_row1 = QHBoxLayout()
        f_row1.setSpacing(6)
        self.search_edit = QLineEdit()
        self.search_edit.setMinimumWidth(0)
        self.search_edit.setPlaceholderText("搜索图号、名称、材料或路线...")
        self.search_edit.textChanged.connect(self._apply_parts_filter)
        f_row1.addWidget(self.search_edit, 1)

        self.filter_count_lbl = QLabel("0 项")
        self.filter_count_lbl.setObjectName("mutedLabel")
        self.filter_count_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        f_row1.addWidget(self.filter_count_lbl, 0)
        left_lay.addLayout(f_row1)

        f_row2 = QHBoxLayout()
        f_row2.setSpacing(4)
        self.cat_filter = QComboBox()
        self.cat_filter.addItems(["全部类别", "仅焊接父件", "仅子件/非焊接父件", "铸铁件", "钢件", "型材件"])
        self.cat_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cat_filter.setMinimumContentsLength(6)
        self.cat_filter.setMinimumWidth(0)
        self.cat_filter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cat_filter.currentIndexChanged.connect(self._apply_parts_filter)
        f_row2.addWidget(self.cat_filter, 1)

        self.review_status_filter = QComboBox()
        self.review_status_filter.addItems([
            "全部复审状态",
            "仅待复审",
            "仅存疑待核",
            "仅已调整",
            "仅已复审",
            "仅计入总成本",
            "仅不计入总成本",
        ])
        self.review_status_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.review_status_filter.setMinimumContentsLength(6)
        self.review_status_filter.setMinimumWidth(0)
        self.review_status_filter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.review_status_filter.currentIndexChanged.connect(self._apply_parts_filter)
        f_row2.addWidget(self.review_status_filter, 1)
        left_lay.addLayout(f_row2)

        # Selection, Filter & Mode Toolbar Row
        f_row3 = QHBoxLayout()
        f_row3.setSpacing(4)
        self.btn_select_all = QPushButton("全选")
        self.btn_select_all.setProperty("compact", "true")
        self.btn_select_all.setFixedHeight(25)
        self.btn_select_all.clicked.connect(self._on_select_all_parts)
        f_row3.addWidget(self.btn_select_all)

        self.btn_select_none = QPushButton("全不选")
        self.btn_select_none.setProperty("compact", "true")
        self.btn_select_none.setFixedHeight(25)
        self.btn_select_none.clicked.connect(self._on_deselect_all_parts)
        f_row3.addWidget(self.btn_select_none)

        inclusion_menu = QMenu(self)
        act_inc_excl_checked = inclusion_menu.addAction("将勾选零件不计入总成本")
        act_inc_excl_checked.triggered.connect(self._on_batch_exclude_checked)
        act_inc_incl_checked = inclusion_menu.addAction("将勾选零件恢复计入总成本")
        act_inc_incl_checked.triggered.connect(self._on_batch_include_checked)
        act_inc_only_checked = inclusion_menu.addAction("仅计入勾选零件（其余排除）")
        act_inc_only_checked.triggered.connect(self._on_batch_only_include_checked)
        act_inc_restore_all = inclusion_menu.addAction("全部恢复计入总成本")
        act_inc_restore_all.triggered.connect(self._include_all_parts)
        inclusion_menu.addSeparator()
        act_inc_new_scheme = inclusion_menu.addAction("按勾选零件新建核算方案...")
        act_inc_new_scheme.triggered.connect(self._on_scheme_new_from_checked)

        self.btn_inclusion_menu = QToolButton(self)
        self.btn_inclusion_menu.setText("计入")
        self.btn_inclusion_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_inclusion_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_inclusion_menu.setProperty("compact", "true")
        self.btn_inclusion_menu.setFixedHeight(25)
        self.btn_inclusion_menu.setMenu(inclusion_menu)
        self.btn_inclusion_menu.setToolTip("批量控制零件是否计入当前核算方案总成本")
        f_row3.addWidget(self.btn_inclusion_menu)

        self.btn_process_only_mode = QPushButton("仅看加工工艺")
        self.btn_process_only_mode.setCheckable(True)
        self.btn_process_only_mode.setProperty("compact", "true")
        self.btn_process_only_mode.setFixedHeight(25)
        self.btn_process_only_mode.setToolTip("切换隐藏/显示成本报价列与成本汇总卡片")
        self.btn_process_only_mode.toggled.connect(self.set_process_only_mode)
        f_row3.addWidget(self.btn_process_only_mode)

        self.verified_only_chk = QCheckBox("仅已识图")
        self.verified_only_chk.setToolTip("仅显示已关联 AI 识图 JSON 规格的零件")
        self.verified_only_chk.toggled.connect(self._apply_parts_filter)
        f_row3.addWidget(self.verified_only_chk)
        f_row3.addStretch(1)
        left_lay.addLayout(f_row3)

        # Non-blocking info banner for empty/skipped unanalyzed sync state
        self.empty_parts_banner = QLabel("")
        self.empty_parts_banner.setObjectName("warnLabel")
        self.empty_parts_banner.setWordWrap(True)
        self.empty_parts_banner.setVisible(False)
        left_lay.addWidget(self.empty_parts_banner)

        self.parts_table = QTableWidget(0, 18)
        self.parts_table.setHorizontalHeaderLabels([
            "选",
            "复审状态",
            "图号",
            "名称",
            "件数",
            "材料",
            "工序路线简览",
            "总工时(h)",
            "综合工单价(元/h)",
            "材料成本(元)",
            "加工成本(元)",
            "热/表处理(元)",
            "单件总成本(元)",
            "小计总成本(元)",
            "模块",
            "净重(kg)",
            "毛坯重(kg)",
            "计入成本",
        ])
        self.parts_table.setAlternatingRowColors(True)
        self.parts_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.parts_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.parts_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.parts_table.setSortingEnabled(True)
        self.parts_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.parts_table.customContextMenuRequested.connect(self._show_parts_context_menu)
        self.parts_table.horizontalHeader().setSortIndicator(2, Qt.SortOrder.AscendingOrder)
        self.parts_table.itemSelectionChanged.connect(self._on_part_row_selected)
        self.parts_table.itemChanged.connect(self._on_parts_table_item_changed)

        hdr = self.parts_table.horizontalHeader()
        hdr.setStretchLastSection(False)
        initial_widths = {
            0: 36,
            1: 68,
            2: 86,
            3: 112,
            4: 46,
            5: 76,
            6: 140,
            7: 72,
            8: 98,
            9: 86,
            10: 86,
            11: 86,
            12: 92,
            13: 92,
            14: 80,
            15: 68,
            16: 74,
            17: 64,
        }
        for col, width in initial_widths.items():
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            hdr.resizeSection(col, width)
        # Keep logical indices 0..16 untouched while visually placing "计入成本" (17) beside "选" (0).
        hdr.moveSection(17, 1)
        left_lay.addWidget(self.parts_table, 1)
        self.tab1_splitter.addWidget(left_pane)

        # === CENTER + RIGHT PANES (PartReviewPanel internal horizontal splitter) ===
        self.review_panel = PartReviewPanel(palette=self._theme_palette)
        self.review_panel.override_updated.connect(self._on_part_override_updated)
        self.review_panel.override_reset.connect(self._on_part_override_reset)
        self.review_panel.advance_next_unreviewed.connect(self._on_advance_next_unreviewed)
        self.review_panel.save_requested.connect(self._on_save_all_reviews_clicked)
        self.review_panel.reuse_history_requested.connect(self._on_reuse_history_for_part)
        self.review_panel.export_part_requested.connect(self._on_export_single_part)
        self.review_panel.import_part_requested.connect(self._on_import_single_part)
        self.review_panel.print_card_requested.connect(self._on_print_single_part_card)
        self.review_panel.cost_inclusion_toggled.connect(self._set_part_cost_inclusion)
        self.tab1_splitter.addWidget(self.review_panel)

        self.tab1_splitter.setStretchFactor(0, 3)
        self.tab1_splitter.setStretchFactor(1, 7)
        self.tab1_splitter.setSizes([450, 1050])
        lay.addWidget(self.tab1_splitter, 1)
        return tab

    def _resolve_part_blueprint_path(self, part: PartItem) -> Optional[Path]:
        """Safely resolve a part's local blueprint file path, blocking UNC/non-local targets."""
        raw = str(part.upright_image or part.blueprint_path or "").strip()
        if not _is_safe_blueprint_file(raw):
            return None
        try:
            return Path(raw).resolve()
        except OSError:
            return None

    def _build_tab_cost_validation(self) -> QWidget:
        self.cost_charts = CostAnalysisChartsWidget(palette=self._theme_palette)
        self.cost_charts.setMinimumHeight(180)

        self.audit_summary_lbl = QLabel("原表错漏校验清单")
        self.audit_summary_lbl.setObjectName("warnLabel")

        self.audit_table = QTableWidget(0, 5)
        self.audit_table.setHorizontalHeaderLabels([
            "严重级别",
            "图号",
            "问题类别",
            "详细校验说明",
            "原表金额影响(元)",
        ])
        self.audit_table.setAlternatingRowColors(True)
        self.audit_table.setShowGrid(False)
        self.audit_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.audit_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        hdr = self.audit_table.horizontalHeader()
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for col in (0, 1, 2, 4):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        self.bom_quote_panel = BomComponentQuotePanel(
            cost_charts=self.cost_charts,
            audit_summary_lbl=self.audit_summary_lbl,
            audit_table=self.audit_table,
            blueprint_resolver=self._resolve_part_blueprint_path,
            palette=self._theme_palette,
        )
        self.bom_quote_panel.set_scheme_menu(self._scheme_menu)
        self.bom_quote_panel.cost_scheme_selected.connect(
            self._on_scheme_selected_by_id
        )
        self.bom_quote_panel.component_inclusion_toggled.connect(
            self._on_component_inclusion_toggled
        )
        self.bom_quote_panel.include_all_components_requested.connect(
            self._include_all_parts
        )
        self.bom_quote_panel.part_inclusion_toggled.connect(
            self._set_part_cost_inclusion
        )
        self.bom_quote_panel.jump_to_part_requested.connect(
            self._on_jump_to_part_from_tab2
        )
        self.bom_quote_panel.new_scheme_from_components_requested.connect(
            self._on_scheme_new_from_components
        )
        self.bom_quote_panel.open_scheme_compare_requested.connect(
            self._open_costing_scheme_dialog
        )
        self.bom_quote_panel.export_customer_quote_requested.connect(
            self.act_exp_quote.trigger
        )
        self.bom_quote_panel.quick_quote_rates_changed.connect(
            self._on_quick_quote_rates_changed
        )
        self.bom_quote_panel.aux_visibility_changed.connect(
            self._on_quote_aux_visibility_changed
        )
        self.bom_quote_panel.detail_tabs.currentChanged.connect(
            self._on_bom_detail_tab_changed
        )
        return self.bom_quote_panel

    def _build_tab_schedule(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(8)

        self.schedule_charts = ScheduleChartsWidget(palette=self._theme_palette)
        self.schedule_charts.setMinimumHeight(320)
        lay.addWidget(self.schedule_charts, 5)

        tables_split = QSplitter(Qt.Orientation.Horizontal)

        self.wc_load_table = QTableWidget(0, 7)
        self.wc_load_table.setHorizontalHeaderLabels([
            "工种/工作中心",
            "总工时(h)",
            "台数",
            "有效日产能(h)",
            "负荷天数",
            "相对负荷%",
            "状态",
        ])
        self.wc_load_table.setAlternatingRowColors(True)
        self.wc_load_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.wc_load_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        tables_split.addWidget(self.wc_load_table)

        self.stage_table = QTableWidget(0, 6)
        self.stage_table.setHorizontalHeaderLabels([
            "阶段",
            "阶段名称",
            "开始(天)",
            "工期(天)",
            "结束(天)",
            "说明",
        ])
        self.stage_table.setAlternatingRowColors(True)
        self.stage_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        s_hdr = self.stage_table.horizontalHeader()
        s_hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for col in range(5):
            s_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        tables_split.addWidget(self.stage_table)
        tables_split.setSizes([520, 760])

        lay.addWidget(tables_split, 5)
        return tab

    def _build_tab_purchased(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(8)

        btn_row = QHBoxLayout()
        self.btn_add_purchased = QPushButton("新增外购/标准件")
        self.btn_del_purchased = QPushButton("删除选中行")
        self.btn_del_purchased.setObjectName("mutedDangerBtn")
        self.btn_save_purchased = QPushButton("保存外购清单")
        self.btn_save_purchased.setObjectName("primaryBtn")
        self.btn_reset_purchased = QPushButton("恢复默认清单")

        self.btn_add_purchased.clicked.connect(self._on_add_purchased_item)
        self.btn_del_purchased.clicked.connect(self._on_del_purchased_item)
        self.btn_save_purchased.clicked.connect(self._on_save_purchased_bom)
        self.btn_reset_purchased.clicked.connect(self._on_reset_purchased_bom)

        for b in (
            self.btn_add_purchased,
            self.btn_del_purchased,
            self.btn_save_purchased,
            self.btn_reset_purchased,
        ):
            b.setProperty("compact", "true")
            b.setIconSize(QSize(14, 14))
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        self.purchased_total_lbl = QLabel("外购件合计：¥0.00")
        self.purchased_total_lbl.setObjectName("accentLabel")
        btn_row.addWidget(self.purchased_total_lbl)
        lay.addLayout(btn_row)

        self.purchased_table = QTableWidget(0, 9)
        self.purchased_table.setHorizontalHeaderLabels([
            "编号",
            "名称",
            "规格型号",
            "类别",
            "单台数量",
            "估算单价(元)",
            "单台小计(元)",
            "采购周期(天)",
            "备注/供应商",
        ])
        self.purchased_table.setAlternatingRowColors(True)
        self.purchased_table.setShowGrid(False)
        self.purchased_table.verticalHeader().setVisible(False)
        self.purchased_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.purchased_table.itemChanged.connect(self._on_purchased_item_edited)
        p_hdr = self.purchased_table.horizontalHeader()
        p_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        p_hdr.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        for col in (0, 1, 3, 4, 5, 6, 7):
            p_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.purchased_table, 1)
        return tab

    def _build_statusbar(self) -> None:
        sb = QStatusBar(self)
        self.setStatusBar(sb)

        self.progress_bar = QProgressBar()
        self.progress_bar.setMaximumWidth(220)
        self.progress_bar.setVisible(False)
        sb.addPermanentWidget(self.progress_bar)

        self.btn_status_log = QPushButton("日志")
        self.btn_status_log.setObjectName("statusFlatBtn")
        self.btn_status_log.setIconSize(QSize(14, 14))
        self.btn_status_log.setFixedHeight(24)
        self.btn_status_log.setToolTip("展开或收起底部操作与核算日志抽屉")
        self.btn_status_log.clicked.connect(
            lambda: self.set_log_drawer_visible(not self.log_drawer.isVisible(), save=True)
        )
        sb.addPermanentWidget(self.btn_status_log)

        self.btn_status_review = QPushButton("复审: 0/0")
        self.btn_status_review.setObjectName("statusFlatBtn")
        self.btn_status_review.setIconSize(QSize(14, 14))
        self.btn_status_review.setFixedHeight(24)
        self.btn_status_review.setToolTip("点击跳转到下一个待复审零件")
        self.btn_status_review.clicked.connect(self.jump_to_next_unreviewed)
        sb.addPermanentWidget(self.btn_status_review)

        self.btn_status_db = QPushButton("数据库: mfg_quote.db")
        self.btn_status_db.setObjectName("statusFlatBtn")
        self.btn_status_db.setIconSize(QSize(14, 14))
        self.btn_status_db.setFixedHeight(24)
        self.btn_status_db.setMaximumWidth(170)
        self.btn_status_db.setToolTip("点击打开设备零件数据库管理与多项目台账")
        self.btn_status_db.clicked.connect(lambda: self.open_project_library(tab_index=0))
        sb.addPermanentWidget(self.btn_status_db)

        self.btn_status_companion_docs = QPushButton("工艺文档: 未载入")
        self.btn_status_companion_docs.setObjectName("statusFlatBtn")
        self.btn_status_companion_docs.setIconSize(QSize(14, 14))
        self.btn_status_companion_docs.setFixedHeight(24)
        self.btn_status_companion_docs.setMaximumWidth(200)
        self.btn_status_companion_docs.setToolTip(f"点击在资源管理器打开图纸目录 {COMPANION_DOCS_DIRNAME}")
        self.btn_status_companion_docs.clicked.connect(self._on_open_current_companion_docs_dir)
        sb.addPermanentWidget(self.btn_status_companion_docs)

        self.btn_status_export_dir = QPushButton("导出目录")
        self.btn_status_export_dir.setObjectName("statusFlatBtn")
        self.btn_status_export_dir.setIconSize(QSize(14, 14))
        self.btn_status_export_dir.setFixedHeight(24)
        self.btn_status_export_dir.setMaximumWidth(190)
        self.btn_status_export_dir.clicked.connect(self._on_open_export_dir)
        sb.addPermanentWidget(self.btn_status_export_dir)

        status_theme_menu = QMenu(sb)
        for tid in THEME_ORDER:
            status_theme_menu.addAction(self._theme_actions[tid])
        self.btn_status_theme = QPushButton("主题")
        self.btn_status_theme.setObjectName("statusFlatBtn")
        self.btn_status_theme.setIconSize(QSize(14, 14))
        self.btn_status_theme.setFixedHeight(24)
        self.btn_status_theme.setMenu(status_theme_menu)
        self.btn_status_theme.setToolTip("快速切换界面主题")
        sb.addPermanentWidget(self.btn_status_theme)

        self.btn_update_notice = QPushButton("")
        self.btn_update_notice.setObjectName("accentBtn")
        self.btn_update_notice.setFixedHeight(22)
        self.btn_update_notice.setVisible(False)
        self.btn_update_notice.setToolTip("发现新版本，点击查看更新详情")
        self.btn_update_notice.clicked.connect(self._show_update_dialog)
        sb.addPermanentWidget(self.btn_update_notice)

        self.lbl_status_version = QLabel(f"v{__version__}")
        self.lbl_status_version.setObjectName("mutedLabel")
        sb.addPermanentWidget(self.lbl_status_version)

        if self._embedded:
            sb.setObjectName("embeddedStatusBar")
            sb.setSizeGripEnabled(False)
            self.btn_status_theme.setVisible(False)
            self.btn_update_notice.setVisible(False)
            self.lbl_status_version.setVisible(False)

        sb.showMessage("就绪：通过「导入」菜单载入 Z25-20 项目或直接拖入 BOM / 规格目录开始分析。")

    # ------------------------------------------------------------------
    # Theme, View Preferences & Activity Logging
    # ------------------------------------------------------------------
    def _persist_ui_prefs(self) -> None:
        saved = save_ui_prefs(self._ui_prefs, self.config_dir)
        if saved is None:
            self.append_log(f"[警告] 无法写入界面偏好设置：{self.config_dir / 'ui_settings.json'}")

    def append_log(self, msg: str) -> None:
        """Append a timestamped message to the collapsible bottom activity log drawer."""
        if not hasattr(self, "log_view"):
            return
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{ts}] {msg}")
        vbar = self.log_view.verticalScrollBar()
        if vbar is not None:
            vbar.setValue(vbar.maximum())

    def set_kpi_strip_visible(self, visible: bool, *, save: bool = True) -> None:
        """Show or hide the top KPI summary strip and optionally persist preference."""
        flag = bool(visible)
        if self._shell_chrome_compact:
            self.kpi_strip.setVisible(False)
        else:
            self.kpi_strip.setVisible(flag)
        self._ui_prefs.show_kpi_strip = flag
        self.act_toggle_kpi.blockSignals(True)
        self.act_toggle_kpi.setChecked(flag)
        self.act_toggle_kpi.blockSignals(False)
        if save:
            self._persist_ui_prefs()

    @staticmethod
    def _section_for_tab_index(tab_index: int) -> str:
        if tab_index in (0, 1):
            return "process"
        if tab_index == 2:
            return "master"
        if tab_index in (3, 5):
            return "cost"
        return "process"

    def _on_goto_cost_analysis_clicked(self) -> None:
        self._navigate_to_tab(3)

    def _navigate_to_tab(self, tab_index: int) -> None:
        if tab_index == 4:
            tab_index = 3
        if self._shell_chrome_compact:
            target_section = self._section_for_tab_index(tab_index)
            if target_section != self._shell_section:
                self.set_shell_section(target_section)
                self.shell_section_requested.emit(target_section)
        self.tabs.setCurrentIndex(tab_index)

    def _apply_quote_tab_labels(self, *, compact_cost: bool) -> None:
        if 3 < self.tabs.count():
            self.tabs.setTabText(3, "1. BOM 组件打包报价" if compact_cost else "3. BOM 组件打包报价")
        if 5 < self.tabs.count():
            self.tabs.setTabText(5, "2. 外购件与标准件" if compact_cost else "4. 外购件与标准件")

    def set_shell_chrome_compact(self, enabled: bool) -> None:
        """Toggle compact chrome when hosted inside MultiProjectShellWindow's activity rail."""
        flag = bool(enabled)
        self._shell_chrome_compact = flag
        if flag:
            self.statusBar().setVisible(False)
            self._act_btn_project_library.setVisible(False)
            self._act_btn_theme_menu.setVisible(False)
            self._act_btn_presets.setVisible(False)
            self._act_cb_rate_profile.setVisible(False)
            self.btn_save_reviews.setObjectName("primaryBtn")
            self.btn_export_menu.setObjectName("")
            for btn in (self.btn_save_reviews, self.btn_export_menu):
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            self._refresh_theme_icons()
            self.set_shell_section(self._shell_section)
        else:
            self.statusBar().setVisible(True)
            self._act_btn_project_library.setVisible(True)
            self._act_btn_theme_menu.setVisible(True)
            self._act_btn_presets.setVisible(True)
            self.btn_save_reviews.setObjectName("accentBtn")
            self.btn_export_menu.setObjectName("successBtn")
            for btn in (self.btn_save_reviews, self.btn_export_menu):
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            self.compact_summary_bar.setVisible(False)
            self.main_toolbar.setVisible(True)
            self._act_btn_import_menu.setVisible(True)
            self._act_btn_project_library.setVisible(True)
            self._act_tb_sep1.setVisible(True)
            self._act_btn_save_reviews.setVisible(True)
            self._act_btn_recalc.setVisible(True)
            self._act_btn_export_menu.setVisible(True)
            self._act_spacer_left.setVisible(True)
            self._act_lbl_quote_toolbar_summary.setVisible(False)
            self._act_lbl_cost_scheme.setVisible(True)
            self._act_cb_cost_scheme.setVisible(True)
            self._act_btn_cost_schemes.setVisible(True)
            self._act_btn_include_all_quote.setVisible(False)
            self._act_spacer_cost.setVisible(False)
            self._act_btn_toggle_quote_aux.setVisible(False)
            self._act_btn_save_quote.setVisible(False)
            self._act_btn_quote_export.setVisible(False)
            self._act_cb_rate_profile.setVisible(True)
            self.bom_quote_panel.set_compact_header_mode(False)
            self._apply_quote_tab_labels(compact_cost=False)
            self.tabs.tabBar().setVisible(True)
            for i in range(self.tabs.count()):
                self.tabs.setTabVisible(i, i != 4)
            if self.tabs.currentIndex() == 4:
                self.tabs.setCurrentIndex(3)
            for card in (self._kpi_card_quote, self._kpi_card_self, self._kpi_card_pur):
                card.setVisible(not self._process_only_mode)
            self.kpi_strip.setVisible(self._ui_prefs.show_kpi_strip)
            self._refresh_theme_icons()

    def set_shell_section(self, section: str) -> None:
        """Switch visible tabs and chrome for shell sections: process, cost, or master."""
        sec = section if section in ("process", "cost", "master") else "process"
        if sec == "process":
            self._shell_section = "process"
            visible_indices = (0, 1)
            self.main_toolbar.setVisible(True)
            show_standalone = not self._shell_chrome_compact
            self._act_btn_import_menu.setVisible(True)
            self._act_btn_project_library.setVisible(show_standalone)
            self._act_tb_sep1.setVisible(True)
            self._act_btn_save_reviews.setVisible(True)
            self._act_btn_recalc.setVisible(True)
            self._act_btn_export_menu.setVisible(True)
            self._act_spacer_left.setVisible(True)
            self._act_cb_rate_profile.setVisible(show_standalone)
            self._act_btn_presets.setVisible(show_standalone)
            self._act_btn_theme_menu.setVisible(show_standalone)
            self._act_lbl_quote_toolbar_summary.setVisible(False)
            self._act_lbl_cost_scheme.setVisible(show_standalone)
            self._act_cb_cost_scheme.setVisible(show_standalone)
            self._act_btn_cost_schemes.setVisible(show_standalone)
            self._act_btn_include_all_quote.setVisible(False)
            self._act_spacer_cost.setVisible(False)
            self._act_btn_toggle_quote_aux.setVisible(False)
            self._act_btn_save_quote.setVisible(False)
            self._act_btn_quote_export.setVisible(False)
            self.bom_quote_panel.set_compact_header_mode(False)
            self._apply_quote_tab_labels(compact_cost=False)
            self.kpi_strip.setVisible(False if self._shell_chrome_compact else self._ui_prefs.show_kpi_strip)
            for i in visible_indices:
                if i < self.tabs.count():
                    self.tabs.setTabVisible(i, True)
            if self.tabs.currentIndex() not in visible_indices:
                self.tabs.setCurrentIndex(0)
            for i in range(self.tabs.count()):
                if i not in visible_indices:
                    self.tabs.setTabVisible(i, False)
            self.compact_summary_bar.setVisible(self._shell_chrome_compact)
            self.tabs.tabBar().setVisible(True)
        elif sec == "cost":
            self._shell_section = "cost"
            visible_indices = (3, 5)
            self.main_toolbar.setVisible(True)
            show_standalone = not self._shell_chrome_compact
            self._act_btn_import_menu.setVisible(show_standalone)
            self._act_btn_project_library.setVisible(show_standalone)
            self._act_tb_sep1.setVisible(show_standalone)
            self._act_btn_save_reviews.setVisible(show_standalone)
            self._act_btn_recalc.setVisible(show_standalone)
            self._act_btn_export_menu.setVisible(show_standalone)
            self._act_spacer_left.setVisible(show_standalone)
            self._act_cb_rate_profile.setVisible(show_standalone)
            self._act_btn_presets.setVisible(show_standalone)
            self._act_btn_theme_menu.setVisible(show_standalone)
            self._act_lbl_cost_scheme.setVisible(True)
            self._act_cb_cost_scheme.setVisible(True)
            self._act_btn_cost_schemes.setVisible(True)
            self._act_btn_include_all_quote.setVisible(self._shell_chrome_compact)
            self._act_spacer_cost.setVisible(self._shell_chrome_compact)
            self._act_btn_toggle_quote_aux.setVisible(self._shell_chrome_compact)
            self._act_btn_save_quote.setVisible(self._shell_chrome_compact)
            self._act_btn_quote_export.setVisible(self._shell_chrome_compact)
            self.bom_quote_panel.set_compact_header_mode(self._shell_chrome_compact)
            self._apply_quote_tab_labels(compact_cost=self._shell_chrome_compact)
            self.kpi_strip.setVisible(False if self._shell_chrome_compact else self._ui_prefs.show_kpi_strip)
            for i in visible_indices:
                if i < self.tabs.count():
                    self.tabs.setTabVisible(i, True)
            if self.tabs.currentIndex() not in visible_indices:
                self.tabs.setCurrentIndex(3)
            for i in range(self.tabs.count()):
                if i not in visible_indices:
                    self.tabs.setTabVisible(i, False)
            self.compact_summary_bar.setVisible(False)
            self.tabs.tabBar().setVisible(True)
            self._sync_quote_scheme_toolbar_placement()
        else:
            self._shell_section = "master"
            self.main_toolbar.setVisible(False)
            self._act_lbl_quote_toolbar_summary.setVisible(False)
            self._act_lbl_cost_scheme.setVisible(False)
            self._act_cb_cost_scheme.setVisible(False)
            self._act_btn_cost_schemes.setVisible(False)
            self._act_btn_include_all_quote.setVisible(False)
            self._act_spacer_cost.setVisible(False)
            self._act_btn_toggle_quote_aux.setVisible(False)
            self._act_btn_save_quote.setVisible(False)
            self._act_btn_quote_export.setVisible(False)
            self.kpi_strip.setVisible(False)
            self.compact_summary_bar.setVisible(False)
            self.rate_settings.ensure_tables_populated()
            if 2 < self.tabs.count():
                self.tabs.setTabVisible(2, True)
                self.tabs.setCurrentIndex(2)
            for i in range(self.tabs.count()):
                if i != 2:
                    self.tabs.setTabVisible(i, False)
            self.tabs.tabBar().setVisible(False)

    def apply_shared_rates(self, cfg: ShopRatesConfig) -> None:
        """Apply rates broadcast from another shell tab without re-emitting rates_changed."""
        self._rates = cfg.model_copy(deep=True)
        self.rate_settings.load_rates(
            self._rates,
            defer_tables=(self._embedded and self._shell_section != "master"),
        )
        self.review_panel.set_rates(self._rates)
        self._sync_rate_profile_combo(self._rates.preset_name)
        self.recalculate()

    def set_log_drawer_visible(self, visible: bool, *, save: bool = True) -> None:
        """Expand or collapse the bottom activity log drawer and optionally persist preference."""
        flag = bool(visible)
        sizes = self.main_v_splitter.sizes()
        if not flag and self.log_drawer.isVisible() and len(sizes) >= 2 and sizes[1] > 40:
            self._last_log_height = sizes[1]

        self.log_drawer.setVisible(flag)
        self._ui_prefs.show_log_drawer = flag
        self.act_toggle_log.blockSignals(True)
        self.act_toggle_log.setChecked(flag)
        self.act_toggle_log.blockSignals(False)

        if flag:
            total_h = max(sum(sizes), self.main_v_splitter.height(), 500)
            target_h = max(110, min(self._last_log_height, total_h // 2))
            self.main_v_splitter.setSizes([max(260, total_h - target_h), target_h])

        self._refresh_theme_icons()
        if save:
            self._persist_ui_prefs()

    def _refresh_theme_icons(self) -> None:
        p = self._theme_palette
        fg = p.text_secondary
        dis = p.text_disabled
        white = "#ffffff"

        # MenuBar submenu icons
        self.menu_theme.setIcon(make_icon("palette", fg, disabled_color=dis, size=14))
        self.menu_database.setIcon(make_icon("database", fg, disabled_color=dis, size=14))

        # Toolbar icons
        self.btn_import_menu.setIcon(make_icon("import", fg, disabled_color=dis, size=15))
        self.btn_project_library.setIcon(make_icon("database", fg, disabled_color=dis, size=15))
        self.btn_save_reviews.setIcon(make_icon("save", white, disabled_color=dis, size=15))
        self.btn_recalc.setIcon(make_icon("refresh", fg, disabled_color=dis, size=15))
        export_icon_fg = fg if self._shell_chrome_compact else white
        self.btn_export_menu.setIcon(make_icon("export", export_icon_fg, disabled_color=dis, size=15))
        self.btn_cost_schemes.setIcon(make_icon("layers", fg, disabled_color=dis, size=15))
        self.btn_toggle_quote_aux.setIcon(make_icon("sliders", fg, disabled_color=dis, size=15))
        self.btn_save_quote.setIcon(make_icon("save", fg, disabled_color=dis, size=15))
        self.btn_quote_export.setIcon(make_icon("export", white, disabled_color=dis, size=15))
        self.btn_presets.setIcon(make_icon("sliders", fg, disabled_color=dis, size=15))
        self.btn_theme_menu.setIcon(make_icon("palette", fg, disabled_color=dis, size=15))

        # Main 6 Tabs icons
        for idx, name in enumerate(("wrench", "layers", "sliders", "chart", "calendar", "package")):
            self.tabs.setTabIcon(idx, make_icon(name, fg, disabled_color=dis, size=15))

        # Tab 6 purchased buttons
        self.btn_add_purchased.setIcon(make_icon("plus", fg, disabled_color=dis, size=14))
        self.btn_del_purchased.setIcon(make_icon("trash", p.kpi_danger_fg, disabled_color=dis, size=14))
        self.btn_save_purchased.setIcon(make_icon("save", white, disabled_color=dis, size=14))
        self.btn_reset_purchased.setIcon(make_icon("reset", fg, disabled_color=dis, size=14))

        # Log drawer icons
        chevron = "chevron-down" if self.log_drawer.isVisible() else "chevron-right"
        self.btn_log_toggle.setIcon(make_icon(chevron, fg, disabled_color=dis, size=14))
        self.btn_log_clear.setIcon(make_icon("trash", fg, disabled_color=dis, size=13))

        # Status bar icons
        self.btn_status_log.setIcon(make_icon("terminal", fg, disabled_color=dis, size=14))
        self.btn_status_review.setIcon(make_icon("check", p.kpi_success_fg, disabled_color=dis, size=14))
        self.btn_status_db.setIcon(make_icon("database", p.kpi_accent_fg, disabled_color=dis, size=14))
        self.btn_status_companion_docs.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))
        self.btn_status_export_dir.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))
        self.btn_status_theme.setIcon(make_icon("palette", fg, disabled_color=dis, size=14))

    def _ensure_app_stylesheet(self, theme_id: str) -> None:
        qss = get_theme_qss(theme_id)
        if self._embedded:
            if self.styleSheet() != qss:
                self.setStyleSheet(qss)
            return
        app = QApplication.instance()
        if app is not None:
            if app.styleSheet() != qss:
                app.setStyleSheet(qss)
        elif self.styleSheet() != qss:
            self.setStyleSheet(qss)

    def apply_embedded_theme(self, theme_id: str) -> None:
        """Apply a host bp2sw theme ID onto this embedded workbench without touching QApplication QSS."""
        mapped_id = _EMBEDDED_THEME_MAP.get(str(theme_id or "").strip(), "dark_cad")
        if self._applied_theme_id == mapped_id:
            return
        self.apply_theme(mapped_id, save=False)

    def apply_theme(self, theme_id: str, *, save: bool = True) -> None:
        """Apply one of the 4 industrial CAD themes live across QSS, icons, tables, viewer, and Matplotlib."""
        palette = get_theme_palette(theme_id)
        self._theme_palette = palette
        self._ui_prefs.theme = palette.id

        self._ensure_app_stylesheet(palette.id)

        for tid, act in self._theme_actions.items():
            act.blockSignals(True)
            act.setChecked(tid == palette.id)
            act.blockSignals(False)

        self.review_panel.apply_theme(palette)
        self.all_steps_widget.apply_theme(palette)
        self.rate_settings.apply_theme(palette)
        self.bom_quote_panel.apply_theme(palette)
        self.cost_charts.apply_theme(palette)
        self.schedule_charts.apply_theme(palette)
        if self._project_library_dialog is not None:
            self._project_library_dialog.apply_theme(palette)

        self._refresh_theme_icons()
        self._applied_theme_id = palette.id
        self._refresh_status_pills()
        if self._shell_chrome_compact:
            self.statusBar().setVisible(False)
            self.set_shell_section(self._shell_section)

        if self.result is not None:
            self._restyle_parts_table()
            self._populate_audit_tab(self.result)
            self._populate_schedule_tab(self.result)

        if save:
            self._persist_ui_prefs()
            self.append_log(f"已切换界面主题：{palette.label}")

    def _refresh_status_pills(self) -> None:
        if self.result is not None:
            self.btn_status_review.setText(
                f"复审: {self.result.reviewed_part_count}/{self.result.total_part_types}"
            )
        else:
            self.btn_status_review.setText("复审: 0/0")

        self.btn_status_db.setText(f"数据库: {self.db.db_path.name}")
        self.btn_status_db.setToolTip(f"当前设备零件数据库：{self.db.db_path}\n点击打开多项目台账与数据库管理")

        if self.drawing_root_dir is not None:
            folder_name = self.drawing_root_dir.name or str(self.drawing_root_dir)
            docs_dir = self.drawing_root_dir / COMPANION_DOCS_DIRNAME
            self.btn_status_companion_docs.setText(
                f"工艺文档: {folder_name}\\{COMPANION_DOCS_DIRNAME}"
            )
            self.btn_status_companion_docs.setToolTip(
                f"点击打开图纸伴生工艺文档目录：{docs_dir}\n自动同步：{'开启' if self._sync_companion_docs else '关闭'}"
            )
        else:
            self.btn_status_companion_docs.setText("工艺文档: 未载入")
            self.btn_status_companion_docs.setToolTip(f"载入项目后自动关联图纸目录 {COMPANION_DOCS_DIRNAME}")

        exp_name = self.export_dir.name or str(self.export_dir)
        self.btn_status_export_dir.setText(f"导出: {exp_name}")
        self.btn_status_export_dir.setToolTip(f"点击打开导出目录：{self.export_dir}")

        short_theme = self._theme_palette.label.split(" (", 1)[0]
        self.btn_status_theme.setText(f"主题: {short_theme}")

        if self.result is not None:
            res = self.result
            all_mods = {(p.module or "未分组零件").strip() or "未分组零件" for p in res.parts}
            inc_mods = {
                (p.module or "未分组零件").strip() or "未分组零件"
                for p in res.parts
                if p.included_in_cost
            }
            self.lbl_compact_summary.setText(
                f"方案: {res.active_scheme_name} ({res.included_part_types}/{res.total_part_types}) · "
                f"计入 {len(inc_mods)}/{len(all_mods)} 组件 · "
                f"总工时 {res.total_hours:,.1f} h · "
                f"整机报价 ¥{res.grand_total_quote:,.0f}"
            )
            status_text = (
                f"方案: {res.active_scheme_name} ({res.included_part_types}/{res.total_part_types})"
                f" | 复审: {res.reviewed_part_count}/{res.total_part_types}"
                f" | 工艺库: {self.db.db_path.name}"
            )
        else:
            self.lbl_compact_summary.setText("方案: 默认全套方案 (0/0) · 计入 0/0 组件 · 总工时 0.0 h · 整机报价 ¥0")
            status_text = f"复审: 0/0 | 工艺库: {self.db.db_path.name}"
        self.shell_status_text_changed.emit(status_text)

    def set_sync_companion_docs(self, enabled: bool, *, save: bool = True) -> None:
        """Toggle automatic saving of companion docs into `<drawing_root>/_工艺文档`."""
        flag = bool(enabled)
        self._sync_companion_docs = flag
        self._ui_prefs.sync_drawing_folder_docs = flag
        self.act_sync_companion_docs.blockSignals(True)
        self.act_sync_companion_docs.setChecked(flag)
        self.act_sync_companion_docs.blockSignals(False)
        self._refresh_status_pills()
        if save:
            self._persist_ui_prefs()
            self.append_log(
                f"保存时自动同步图纸目录 {COMPANION_DOCS_DIRNAME}：{'已开启' if flag else '已关闭'}"
            )

    # ------------------------------------------------------------------
    # Drag-and-Drop Support
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            if any(u.isLocalFile() for u in mime.urls()):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return
        local_paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]
        if not local_paths:
            event.ignore()
            return
        self.handle_dropped_paths(local_paths)
        event.acceptProposedAction()

    @staticmethod
    def _is_reviewed_workbook(xlsx_path: Path) -> bool:
        import openpyxl

        wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
        try:
            return bool(_REVIEWED_WORKBOOK_SHEETS.intersection(wb.sheetnames))
        finally:
            wb.close()

    def handle_dropped_paths(self, paths: List[str]) -> str:
        """Classify dropped local paths (project folder / reviewed Excel / BOM Excel / specs JSON dir) safely."""
        xlsx_candidates: List[Path] = []
        project_folders: List[Path] = []
        spec_dirs: List[Path] = []

        for raw in paths:
            if not raw:
                continue
            p = Path(raw)
            if not p.exists():
                continue
            if p.is_file() and p.suffix.lower() == ".xlsx":
                xlsx_candidates.append(p)
            elif p.is_dir():
                has_companion_manifest = (
                    (p / COMPANION_DOCS_DIRNAME / MANIFEST_FILENAME).is_file()
                    or (p.name == COMPANION_DOCS_DIRNAME and (p / MANIFEST_FILENAME).is_file())
                )
                if has_companion_manifest:
                    project_folders.append(p)
                    continue
                try:
                    has_json = any(
                        child.is_file() and child.suffix.lower() == ".json"
                        for child in p.iterdir()
                    )
                except OSError:
                    has_json = False
                if has_json:
                    spec_dirs.append(p)

        if not xlsx_candidates and not project_folders and not spec_dirs:
            msg = "拖入的文件不受支持（请拖入 .xlsx BOM/复审总表、含 _工艺文档 的图纸目录或含 .json 规格目录）。"
            self.statusBar().showMessage(msg)
            self.append_log(f"[拖放忽略] {msg}")
            return "ignored"

        try:
            if project_folders and not xlsx_candidates:
                chosen_folder = project_folders[0]
                discovered = discover_project_in_folder(chosen_folder)
                if discovered is None:
                    raise ValueError(f"图纸目录中未找到有效的 BOM Excel：{chosen_folder}")
                bom_p, specs_p, bp_p = discovered
                self.load_project(bom_p, specs_p, bp_p)
                self.append_log(f"[拖放图纸目录] 已自动载入项目：{chosen_folder.name} ({bom_p.name})")
                return "project_folder"

            if spec_dirs and not xlsx_candidates:
                chosen_dir = spec_dirs[0]
                if self.bom_path is not None:
                    self.load_project(self.bom_path, chosen_dir, self.blueprints_dir)
                else:
                    self.specs_dir = chosen_dir
                    self.statusBar().showMessage(f"已设定图纸规格目录：{chosen_dir}")
                self.append_log(f"[拖放] 已加载图纸规格目录：{chosen_dir}")
                return "specs_dir"

            xlsx_path = xlsx_candidates[0]
            target_specs = spec_dirs[0] if spec_dirs else self.specs_dir

            if self.result is not None and self._is_reviewed_workbook(xlsx_path):
                cnt = self.import_reviewed_excel(xlsx_path)
                if spec_dirs:
                    self.specs_dir = target_specs
                msg = f"已拖放导入已复审 Excel（{xlsx_path.name}），更新 {cnt} 项零件复审并重算总成本"
                self.statusBar().showMessage(msg)
                self.append_log(f"[拖放导入] {msg}")
                return "reviewed_excel"

            self.load_project(xlsx_path, target_specs, self.blueprints_dir)
            self.append_log(f"[拖放载入] 已加载 BOM Excel：{xlsx_path.name}")
            return "bom_excel"
        except Exception as exc:
            err_msg = f"拖放处理失败：{type(exc).__name__}: {exc}"
            self.statusBar().showMessage(err_msg)
            self.append_log(f"[拖放失败] {err_msg}")
            return "error"

    # ------------------------------------------------------------------
    # Config Persistence & Rate Profile Sync
    # ------------------------------------------------------------------
    def _sync_rate_profile_combo(self, preset_name: str) -> None:
        self._syncing_rate_profile = True
        try:
            idx = self.cb_rate_profile.findText(preset_name)
            if idx >= 0:
                self.cb_rate_profile.setCurrentIndex(idx)
            self.cb_rate_profile.setToolTip(f"当前费率方案：{preset_name}")
        finally:
            self._syncing_rate_profile = False

    def _on_toolbar_rate_profile_changed(self, idx: int) -> None:
        if self._syncing_rate_profile or idx < 0:
            return
        key = str(self.cb_rate_profile.itemData(idx) or "")
        if key == "workshop":
            self.rate_settings.apply_workshop_preset()
        elif key == "flat40":
            self.rate_settings.apply_flat40_preset()
        elif key == "high_tier":
            self.rate_settings.apply_high_tier_preset()

    def _load_persisted_configs(self) -> None:
        ensure_writable_config_dir(self.config_dir)
        try:
            ShopRatesConfig.bootstrap_default_configs(self.config_dir)
            self._rates = ShopRatesConfig.load_all_presets(self.config_dir, bootstrap=False)
        except Exception as exc:
            self._rates = ShopRatesConfig.workshop_standard_rates()
            QMessageBox.warning(
                self,
                "基础参数预置库读取异常",
                f"本地基础参数预置库存在损坏或格式错误，已回退默认车间实务基准:\n{self.config_dir}\n{exc}",
            )

        self.rate_settings.load_rates(self._rates, defer_tables=self._embedded)
        self.review_panel.set_rates(self._rates)
        self._sync_rate_profile_combo(self._rates.preset_name)

        reviews_path = self.config_dir / "part_reviews.json"
        legacy_path = self.config_dir / "process_overrides.json"
        if not self.db.list_projects() and (reviews_path.exists() or legacy_path.exists()):
            try:
                self._legacy_global_reviews = load_part_reviews(
                    reviews_path, legacy_overrides_path=legacy_path
                )
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    "复审配置读取异常",
                    f"本地人工复审配置文件损坏:\n{reviews_path}\n{exc}",
                )

    def save_all_reviews_and_rates(
        self,
        *,
        snapshot_label: Optional[str] = None,
        snapshot_notes: str = "",
    ) -> tuple[Path, Path]:
        """Flush edits, recalculate, persist 5 presets + SQLite DB (+ presets & WAL checkpoint) + companion docs."""
        self.review_panel.flush_pending_edits()
        self._rates = self.rate_settings.collect_rates()
        self.review_panel.set_rates(self._rates)
        self._sync_rate_profile_combo(self._rates.preset_name)
        self.recalculate()

        reviews_path = save_part_reviews(self.config_dir / "part_reviews.json", self._part_reviews)
        if self._external_mode and self.export_dir is not None:
            try:
                self.export_dir.mkdir(parents=True, exist_ok=True)
                save_part_reviews(self.export_dir / "part_reviews.json", self._part_reviews)
            except (PermissionError, OSError) as exc:
                self.append_log(
                    f"[警告] 无法写入项目报价目录复审文件 ({self.export_dir / 'part_reviews.json'})：{exc}"
                )
        saved_presets = self._rates.save_all_presets(self.config_dir)
        self.db.save_presets_snapshot(self._rates)
        if self.project_key:
            self._save_costing_schemes()

        if self.result is not None and self.project_key and (self.result.parts or not self._external_mode):
            self.last_project_id = self.db.save_project_state(
                self.result,
                self._part_reviews,
                project_key=self.project_key,
                drawing_root_dir=self.drawing_root_dir,
                bom_path=self.bom_path,
                specs_dir=self.specs_dir,
                blueprints_dir=self.blueprints_dir,
                snapshot_label=snapshot_label,
                snapshot_notes=snapshot_notes,
            )

        self.db.checkpoint()

        self.last_companion_docs_dir = None
        if (
            self._sync_companion_docs
            and self.result is not None
            and self.drawing_root_dir is not None
        ):
            try:
                synced = sync_companion_docs(
                    self.drawing_root_dir,
                    self.result,
                    self._part_reviews,
                    bom_path=self.bom_path,
                    specs_dir=self.specs_dir,
                    blueprints_dir=self.blueprints_dir,
                )
                self.last_companion_docs_dir = synced["docs_dir"]
                self.append_log(f"已同步图纸伴生工艺文档：{self.last_companion_docs_dir}")
            except (PermissionError, OSError, ValueError) as exc:
                self.append_log(
                    f"[警告] 图纸目录 {COMPANION_DOCS_DIRNAME} 同步失败（本地数据库已保存成功）：{exc}"
                )

        self._reviews_dirty = False
        self._refresh_status_pills()
        self._refresh_library_dialog_if_open()
        self.append_log(
            f"已保存复审调参、5 套基础参数预置库及本地数据库 ({self.db.db_path.name})。"
        )
        return reviews_path, saved_presets["shop_rates"]

    def _persist_current_reviews_quietly(self, *, flush_panel: bool = True) -> None:
        """Persist current in-memory reviews quietly to export_dir, SQLite DB, and existing companion docs."""
        if flush_panel and hasattr(self, "review_panel") and shiboken6.isValid(self.review_panel):
            try:
                self.review_panel.flush_pending_edits()
            except RuntimeError as exc:
                logger.warning("Failed flushing review panel edits: %s", exc)

        if self._external_mode and self.export_dir is not None:
            try:
                self.export_dir.mkdir(parents=True, exist_ok=True)
                save_part_reviews(self.export_dir / "part_reviews.json", self._part_reviews)
            except OSError as exc:
                logger.warning("Failed persisting external part_reviews.json: %s", exc)

        if self.result is not None and self.project_key and (self.result.parts or not self._external_mode):
            try:
                self.last_project_id = self.db.save_project_state(
                    self.result,
                    self._part_reviews,
                    project_key=self.project_key,
                    drawing_root_dir=self.drawing_root_dir,
                    bom_path=self.bom_path,
                    specs_dir=self.specs_dir,
                    blueprints_dir=self.blueprints_dir,
                )
            except (ValueError, sqlite3.Error, OSError) as exc:
                logger.warning("Failed persisting SQLite project state: %s", exc)

        if (
            self._sync_companion_docs
            and self.result is not None
            and self.drawing_root_dir is not None
            and (self.drawing_root_dir / COMPANION_DOCS_DIRNAME).is_dir()
        ):
            try:
                synced = sync_companion_docs(
                    self.drawing_root_dir,
                    self.result,
                    self._part_reviews,
                    bom_path=self.bom_path,
                    specs_dir=self.specs_dir,
                    blueprints_dir=self.blueprints_dir,
                    include_html_summary=False,
                )
                self.last_companion_docs_dir = synced["docs_dir"]
            except (PermissionError, OSError, ValueError) as exc:
                logger.warning("Failed updating companion docs quietly: %s", exc)

        if getattr(self, "db", None) is not None:
            try:
                self.db.checkpoint()
            except (sqlite3.Error, OSError) as exc:
                logger.warning("SQLite WAL checkpoint failed during quiet persist: %s", exc)

        self._reviews_dirty = False

    # ------------------------------------------------------------------
    # Project Loading & Recalculation (Dual-Track Project-Isolated)
    # ------------------------------------------------------------------
    def _resolve_project_reviews_dual_track(
        self,
        *,
        bom_path: Path,
        drawing_root_dir: Optional[Path],
        project_key: str,
        parts: List[PartItem],
    ) -> tuple[Dict[str, PartReviewOverride], Optional[dict], bool]:
        """Resolve isolated per-project reviews comparing SQLite DB vs `<drawing_root>/_工艺文档` timestamps."""
        db_reviews, db_ts = self.db.load_project_reviews(project_key)
        db_exists = db_ts is not None

        manifest: Optional[dict] = None
        doc_reviews: Dict[str, PartReviewOverride] = {}
        doc_ts: Optional[str] = None
        doc_exists = False

        if drawing_root_dir is not None:
            raw_manifest, raw_doc_reviews, raw_doc_ts = load_companion_docs(drawing_root_dir)
            if (raw_manifest is not None or raw_doc_ts is not None) and _companion_manifest_matches_bom(
                raw_manifest, drawing_root_dir, bom_path
            ):
                manifest = raw_manifest
                doc_reviews = raw_doc_reviews
                doc_ts = raw_doc_ts
                doc_exists = True

        if db_exists and doc_exists:
            db_dt = parse_iso_timestamp(db_ts)
            doc_dt = parse_iso_timestamp(doc_ts)
            if doc_dt is not None and db_dt is not None:
                if doc_dt > db_dt:
                    return doc_reviews, manifest, False
                if db_dt > doc_dt:
                    return db_reviews, manifest, False
            # Tie or unparseable timestamp: prefer doc_reviews if non-empty, else db_reviews
            chosen = doc_reviews if doc_reviews else db_reviews
            return chosen, manifest, False

        if doc_exists:
            return doc_reviews, manifest, False
        if db_exists:
            return db_reviews, manifest, False

        # Neither DB nor companion docs has a record for this project:
        # Migrate legacy global config/part_reviews.json ONCE only for Z25-20!
        if (
            self._legacy_global_reviews
            and not self._legacy_reviews_migrated
            and _is_legacy_z25_bom(bom_path)
        ):
            valid_dnos = {p.drawing_no for p in parts}
            migrated = {
                dno: ov.model_copy(deep=True)
                for dno, ov in self._legacy_global_reviews.items()
                if dno in valid_dnos
            }
            return migrated, manifest, True

        return {}, manifest, False

    def load_z25_project(self) -> None:
        """Load the default real Z25-20 BOM Excel, JSON specs, blueprints, and purchased BOM."""
        self.load_project(
            bom_path=DEFAULT_Z25_BOM_XLSX,
            specs_dir=DEFAULT_Z25_SPECS_DIR if DEFAULT_Z25_SPECS_DIR.exists() else None,
            blueprints_dir=DEFAULT_Z25_BLUEPRINTS_DIR if DEFAULT_Z25_BLUEPRINTS_DIR.exists() else None,
        )

    def load_project(
        self,
        bom_path: Path,
        specs_dir: Optional[Path] = None,
        blueprints_dir: Optional[Path] = None,
    ) -> None:
        next_parts = load_z25_bom_excel(bom_path)
        if specs_dir is not None and specs_dir.exists():
            next_parts = merge_json_specs(next_parts, specs_dir, blueprints_dir)

        saved_pur_path = self.config_dir / "purchased_bom.json"
        if saved_pur_path.exists():
            next_purchased = load_purchased_bom(saved_pur_path)
        else:
            next_purchased = load_purchased_bom(specs_dir)

        next_drawing_root = resolve_drawing_root_dir(bom_path, specs_dir, blueprints_dir)
        next_project_key = canonical_project_key(bom_path, next_drawing_root)

        resolved_reviews, companion_manifest, used_legacy_migration = (
            self._resolve_project_reviews_dual_track(
                bom_path=bom_path,
                drawing_root_dir=next_drawing_root,
                project_key=next_project_key,
                parts=next_parts,
            )
        )

        if _is_legacy_z25_bom(bom_path):
            next_project_name = "板式送料机 Z25-20"
        elif companion_manifest and str(companion_manifest.get("project_name") or "").strip():
            next_project_name = str(companion_manifest["project_name"]).strip()
        else:
            next_project_name = bom_path.stem

        next_findings = audit_bom(next_parts, xlsx_path=bom_path)
        next_schemes, next_active_scheme_id = self._load_costing_schemes_for_project(
            next_project_key
        )
        active_scheme = next(
            (s for s in next_schemes if s.scheme_id == next_active_scheme_id),
            next_schemes[0],
        )
        next_result = analyze_project(
            next_parts,
            next_purchased,
            self._rates,
            audit_findings=next_findings,
            project_name=next_project_name,
            bom_path=str(bom_path),
            specs_dir=str(specs_dir or ""),
            review_overrides=resolved_reviews,
            excluded_drawing_nos=active_scheme.excluded_drawing_nos,
            scheme_id=active_scheme.scheme_id,
            scheme_name=active_scheme.name,
        )

        # Commit project state transactionally only after parsing & analysis succeed
        self._external_mode = False
        self._external_source_label = ""
        self.bom_path = bom_path
        self.specs_dir = specs_dir
        self.blueprints_dir = blueprints_dir
        self.drawing_root_dir = next_drawing_root
        self.project_key = next_project_key
        self.project_name = next_project_name
        self._raw_parts = next_parts
        self._purchased_items = next_purchased
        self._audit_findings = next_findings
        self._part_reviews = resolved_reviews
        self._reviews_dirty = False
        self._costing_schemes = next_schemes
        self._active_scheme_id = next_active_scheme_id
        self.result = next_result
        self._checked_drawing_nos.intersection_update({p.drawing_no for p in next_parts})
        if used_legacy_migration:
            self._legacy_reviews_migrated = True

        # Upsert project into SQLite immediately (no snapshot spam and NO disk write to drawing folder on load!)
        if self.project_key:
            self.last_project_id = self.db.save_project_state(
                next_result,
                self._part_reviews,
                project_key=self.project_key,
                drawing_root_dir=self.drawing_root_dir,
                bom_path=self.bom_path,
                specs_dir=self.specs_dir,
                blueprints_dir=self.blueprints_dir,
            )

        self._refresh_all_views()
        self._refresh_library_dialog_if_open()

        msg = (
            f"已载入 {bom_path.name}（{len(next_parts)} 种自制零件，"
            f"{sum(1 for p in next_parts if p.has_json_spec)} 种已核验JSON规格）"
        )
        self.statusBar().showMessage(msg)
        self.append_log(msg)

    def _resolve_external_reviews(
        self,
        exp_dir: Path,
        project_key: str,
    ) -> Dict[str, PartReviewOverride]:
        """Resolve newest valid PartReviewOverride map across exp_dir/part_reviews.json, companion docs, and SQLite."""
        candidates: List[tuple[Optional[datetime.datetime], bool, Dict[str, PartReviewOverride]]] = []

        direct_path = exp_dir / "part_reviews.json"
        if direct_path.is_file():
            try:
                direct_revs = load_part_reviews(direct_path)
                mtime = direct_path.stat().st_mtime
                direct_dt = datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
                candidates.append((direct_dt, bool(direct_revs), direct_revs))
            except (ValueError, OSError) as exc:
                self.append_log(f"[警告] 读取项目目录复审配置失败 ({direct_path.name})：{exc}")

        try:
            _manifest, doc_revs, doc_ts = load_companion_docs(exp_dir)
            if _manifest is not None or doc_ts is not None:
                candidates.append((parse_iso_timestamp(doc_ts), bool(doc_revs), doc_revs))
        except (ValueError, OSError) as exc:
            self.append_log(f"[警告] 读取伴生工艺文档复审配置失败 ({exp_dir / COMPANION_DOCS_DIRNAME})：{exc}")

        if project_key:
            try:
                db_revs, db_ts = self.db.load_project_reviews(project_key)
                if db_ts is not None:
                    candidates.append((parse_iso_timestamp(db_ts), bool(db_revs), db_revs))
            except (ValueError, sqlite3.Error) as exc:
                self.append_log(f"[警告] 读取数据库项目复审配置失败 ({project_key})：{exc}")

        chosen: Dict[str, PartReviewOverride] = {}
        if candidates:
            min_dt = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
            candidates.sort(key=lambda item: (item[0] or min_dt, 1 if item[1] else 0), reverse=True)
            chosen = {dno: ov.model_copy(deep=True) for dno, ov in candidates[0][2].items()}
        return chosen

    def load_external_parts(
        self,
        parts: List[PartItem],
        *,
        project_name: str,
        export_dir: Path,
        source_label: str = "蓝图转 SW 工作台",
        bom_path: Optional[str] = None,
        skipped_unanalyzed_count: int = 0,
    ) -> ProjectAnalysisResult:
        """Load parts pushed live from an external host workbench (e.g. bp2sw) with review persistence."""
        exp_dir = Path(export_dir)
        next_project_key = canonical_project_key(None, exp_dir)
        same_external_project = self._external_mode and self.project_key == next_project_key

        if hasattr(self, "review_panel") and shiboken6.isValid(self.review_panel):
            self.review_panel.flush_pending_edits()

        if same_external_project:
            # Live in-memory reviews are authoritative on same-project re-sync (prevents reset resurrection)
            loaded_reviews = {
                dno: ov.model_copy(deep=True)
                for dno, ov in self._part_reviews.items()
                if not ov.is_empty_default()
            }
            next_reviews_dirty = self._reviews_dirty
        else:
            if self._external_mode and self.project_key and self._reviews_dirty:
                self._persist_current_reviews_quietly(flush_panel=False)
            loaded_reviews = self._resolve_external_reviews(exp_dir, next_project_key)
            next_reviews_dirty = False

        next_parts = [p.model_copy(deep=True) for p in parts]
        next_purchased = (
            [item.model_copy(deep=True) for item in self._purchased_items]
            if same_external_project
            else []
        )
        next_bom_path = Path(bom_path) if (bom_path and str(bom_path).strip()) else None

        if same_external_project:
            next_schemes = [s.model_copy(deep=True) for s in self._costing_schemes]
            next_active_scheme_id = self._active_scheme_id
        else:
            next_schemes, next_active_scheme_id = self._load_costing_schemes_for_project(
                next_project_key
            )
        if not next_schemes:
            next_schemes = [CostingScheme(scheme_id="default", name="默认全套方案")]
            next_active_scheme_id = "default"
        active_scheme = next(
            (s for s in next_schemes if s.scheme_id == next_active_scheme_id),
            next_schemes[0],
        )

        next_result = analyze_project(
            next_parts,
            next_purchased,
            self._rates,
            audit_findings=[],
            project_name=project_name,
            bom_path=str(next_bom_path or ""),
            specs_dir="",
            review_overrides=loaded_reviews,
            excluded_drawing_nos=active_scheme.excluded_drawing_nos,
            scheme_id=active_scheme.scheme_id,
            scheme_name=active_scheme.name,
        )

        self.export_dir = exp_dir
        self.drawing_root_dir = exp_dir
        self.project_name = project_name
        self.project_key = next_project_key
        self.bom_path = next_bom_path
        self.specs_dir = None
        self.blueprints_dir = None
        self._external_mode = True
        self._external_source_label = source_label
        self._skipped_unanalyzed_count = max(0, int(skipped_unanalyzed_count))
        self._raw_parts = next_parts
        self._purchased_items = next_purchased
        self._audit_findings = []
        self._part_reviews = loaded_reviews
        self._reviews_dirty = next_reviews_dirty
        self._costing_schemes = next_schemes
        self._active_scheme_id = next_active_scheme_id
        self.result = next_result

        valid_dnos = {p.drawing_no for p in next_parts}
        self._checked_drawing_nos.intersection_update(valid_dnos)

        if self.project_key and next_parts:
            self.last_project_id = self.db.save_project_state(
                next_result,
                self._part_reviews,
                project_key=self.project_key,
                drawing_root_dir=self.drawing_root_dir,
                bom_path=self.bom_path,
                specs_dir=None,
                blueprints_dir=None,
            )

        self._refresh_all_views()
        self._refresh_library_dialog_if_open()

        skip_note = (
            f"，已跳过 {self._skipped_unanalyzed_count} 项未识图空白图纸"
            if self._skipped_unanalyzed_count > 0
            else ""
        )
        if not next_parts:
            msg = (
                "当前项目暂无已识图或含 BOM 的零件，请先在工作台 1 完成 AI 识图或导入 BOM 后再同步计算工艺与成本"
                + skip_note
            )
        else:
            msg = (
                f"已从「{source_label}」同步 {len(next_parts)} 种零件"
                f"（项目：{project_name}，报价目录：{exp_dir.name}）{skip_note}"
            )
        self.statusBar().showMessage(msg)
        self.append_log(msg)
        if self._shell_chrome_compact:
            self.statusBar().setVisible(False)
            self.set_shell_section(self._shell_section)
        return next_result

    def recalculate(self) -> None:
        if not self._raw_parts and not self._external_mode:
            return
        active_scheme = self._active_costing_scheme()
        self.result = analyze_project(
            self._raw_parts,
            self._purchased_items,
            self._rates,
            audit_findings=self._audit_findings,
            project_name=self.project_name,
            bom_path=str(self.bom_path or ""),
            specs_dir=str(self.specs_dir or ""),
            review_overrides=self._part_reviews,
            excluded_drawing_nos=active_scheme.excluded_drawing_nos,
            scheme_id=active_scheme.scheme_id,
            scheme_name=active_scheme.name,
        )
        self._refresh_all_views()

    # ------------------------------------------------------------------
    # Costing Scheme Management & Per-Part Cost Exclusion
    # ------------------------------------------------------------------
    def _active_costing_scheme(self) -> CostingScheme:
        for sch in self._costing_schemes:
            if sch.scheme_id == self._active_scheme_id:
                return sch
        if not self._costing_schemes:
            self._costing_schemes = [CostingScheme(scheme_id="default", name="默认全套方案")]
        self._active_scheme_id = self._costing_schemes[0].scheme_id
        return self._costing_schemes[0]

    def _load_costing_schemes_for_project(
        self, project_key: str
    ) -> Tuple[List[CostingScheme], str]:
        if not project_key:
            return [CostingScheme(scheme_id="default", name="默认全套方案")], "default"
        try:
            schemes, active_id = self.db.load_project_costing_schemes(project_key)
        except (ValueError, sqlite3.Error, OSError) as exc:
            logger.warning("Failed loading costing schemes for %r: %s", project_key, exc)
            return [CostingScheme(scheme_id="default", name="默认全套方案")], "default"
        if not schemes:
            return [CostingScheme(scheme_id="default", name="默认全套方案")], "default"
        valid_ids = {s.scheme_id for s in schemes}
        if active_id not in valid_ids:
            active_id = schemes[0].scheme_id
        return schemes, active_id

    def _save_costing_schemes(self) -> None:
        if not self.project_key:
            return
        try:
            self.db.save_project_costing_schemes(
                self.project_key,
                self._costing_schemes,
                self._active_scheme_id,
            )
        except (ValueError, sqlite3.Error, OSError) as exc:
            logger.warning("Failed saving costing schemes for %r: %s", self.project_key, exc)
            self.append_log(f"[警告] 保存核算方案失败：{exc}")

    def _update_quote_toolbar_summary(self) -> None:
        if not hasattr(self, "lbl_quote_toolbar_summary"):
            return
        fm = self.lbl_quote_toolbar_summary.fontMetrics()
        res = self.result
        if res is None:
            active = self._active_costing_scheme()
            elided_name = fm.elidedText(active.name, Qt.TextElideMode.ElideRight, 220)
            full_text = f"报价方案：{active.name}"
            self.lbl_quote_toolbar_summary.setText(f"报价方案：{elided_name}")
            self.lbl_quote_toolbar_summary.setToolTip(full_text)
            return
        mod_map: Dict[str, List[PartItem]] = {}
        for part in res.parts:
            mod = (part.module or "未分组零件").strip() or "未分组零件"
            mod_map.setdefault(mod, []).append(part)
        tot_mod = len(mod_map)
        inc_mod = sum(
            1 for ps in mod_map.values() if any(p.included_in_cost for p in ps)
        )
        suffix = f"计入 {inc_mod}/{tot_mod} 组件 ({res.included_part_types}/{res.total_part_types} 种零件)"
        elided_name = fm.elidedText(res.active_scheme_name, Qt.TextElideMode.ElideRight, 220)
        full_text = f"报价方案：{res.active_scheme_name} · {suffix}"
        self.lbl_quote_toolbar_summary.setText(f"报价方案：{elided_name} · {suffix}")
        self.lbl_quote_toolbar_summary.setToolTip(full_text)

    def _sync_quote_scheme_toolbar_placement(self) -> None:
        if not hasattr(self, "_act_lbl_quote_toolbar_summary"):
            return
        if self._shell_chrome_compact and self._shell_section == "cost":
            scheme_in_aux = (
                self.tabs.currentIndex() == 3
                and hasattr(self, "bom_quote_panel")
                and self.bom_quote_panel.is_aux_panel_visible()
            )
            self._act_lbl_cost_scheme.setVisible(not scheme_in_aux)
            self._act_cb_cost_scheme.setVisible(not scheme_in_aux)
            self._act_btn_cost_schemes.setVisible(not scheme_in_aux)
            self._act_btn_include_all_quote.setVisible(not scheme_in_aux)
            self._act_lbl_quote_toolbar_summary.setVisible(scheme_in_aux)
            if scheme_in_aux:
                self._update_quote_toolbar_summary()
        else:
            self._act_lbl_quote_toolbar_summary.setVisible(False)

    def _sync_cost_scheme_combo(self) -> None:
        if not hasattr(self, "cb_cost_scheme"):
            return
        total_parts = len(self._raw_parts)
        valid_dnos = {p.drawing_no for p in self._raw_parts}
        self._syncing_cost_scheme = True
        try:
            self.cb_cost_scheme.clear()
            selected_idx = 0
            for idx, sch in enumerate(self._costing_schemes):
                excl_in_proj = sum(1 for d in sch.excluded_drawing_nos if d in valid_dnos)
                inc_cnt = max(0, total_parts - excl_in_proj)
                self.cb_cost_scheme.addItem(f"{sch.name} ({inc_cnt}/{total_parts})", sch.scheme_id)
                if sch.scheme_id == self._active_scheme_id:
                    selected_idx = idx
            self.cb_cost_scheme.setCurrentIndex(selected_idx)
            active = self._active_costing_scheme()
            excl_active = sum(1 for d in active.excluded_drawing_nos if d in valid_dnos)
            self.cb_cost_scheme.setToolTip(
                f"当前核算方案：{active.name}\n计入 {max(0, total_parts - excl_active)} / {total_parts} 种零件，排除 {excl_active} 种"
            )
            self._act_scheme_delete.setEnabled(len(self._costing_schemes) > 1)
        finally:
            self._syncing_cost_scheme = False
        if hasattr(self, "bom_quote_panel"):
            self.bom_quote_panel.set_costing_schemes(
                self._costing_schemes,
                self._active_scheme_id,
                total_parts,
                valid_dnos,
            )
        self._update_quote_toolbar_summary()

    def _on_scheme_selected_by_id(self, scheme_id: str) -> None:
        sid = str(scheme_id or "").strip()
        if not sid or sid == self._active_scheme_id:
            return
        if not any(s.scheme_id == sid for s in self._costing_schemes):
            return
        self._active_scheme_id = sid
        self._save_costing_schemes()
        self.recalculate()
        active = self._active_costing_scheme()
        self.append_log(f"已切换核算方案：{active.name}")

    def _on_cost_scheme_combo_changed(self, idx: int) -> None:
        if self._syncing_cost_scheme or idx < 0:
            return
        sid = str(self.cb_cost_scheme.itemData(idx) or "").strip()
        self._on_scheme_selected_by_id(sid)

    def _set_part_cost_inclusion(self, drawing_no: str, included: bool) -> None:
        dno = str(drawing_no or "").strip()
        if not dno:
            return
        active = self._active_costing_scheme()
        excl = set(active.excluded_drawing_nos)
        changed = False
        if included:
            if dno in excl:
                excl.discard(dno)
                changed = True
        else:
            if dno not in excl:
                excl.add(dno)
                changed = True
        if not changed:
            return
        active.excluded_drawing_nos = sorted(excl)
        self._save_costing_schemes()
        self.recalculate()
        state_lbl = "恢复计入总成本" if included else "不计入总成本"
        self.append_log(f"方案「{active.name}」：{dno} 已设置为{state_lbl}。")

    def _batch_set_cost_inclusion(self, drawing_nos: Collection[str], included: bool) -> None:
        targets = {str(d or "").strip() for d in drawing_nos if str(d or "").strip()}
        if not targets:
            QMessageBox.information(self, "未勾选零件", "请先在左侧列表「选」列勾选需要操作的零件。")
            return
        active = self._active_costing_scheme()
        excl = set(active.excluded_drawing_nos)
        if included:
            excl -= targets
        else:
            excl |= targets
        active.excluded_drawing_nos = sorted(excl)
        self._save_costing_schemes()
        self.recalculate()
        action_lbl = "恢复计入" if included else "不计入"
        self.append_log(f"方案「{active.name}」：已批量将 {len(targets)} 种零件设为{action_lbl}总成本。")

    def _only_include_drawings(self, keep_drawing_nos: Collection[str]) -> None:
        valid_dnos = {p.drawing_no for p in self._raw_parts}
        keep = {
            str(d or "").strip()
            for d in keep_drawing_nos
            if str(d or "").strip() in valid_dnos
        }
        if not keep:
            QMessageBox.information(self, "未勾选零件", "请先勾选要保留计入总成本的零件。")
            return
        active = self._active_costing_scheme()
        active.excluded_drawing_nos = [p.drawing_no for p in self._raw_parts if p.drawing_no not in keep]
        self._save_costing_schemes()
        self.recalculate()
        self.append_log(f"方案「{active.name}」：已设置为仅计入 {len(keep)} 种勾选零件。")

    def _include_all_parts(self) -> None:
        active = self._active_costing_scheme()
        if not active.excluded_drawing_nos:
            return
        active.excluded_drawing_nos = []
        self._save_costing_schemes()
        self.recalculate()
        self.append_log(f"方案「{active.name}」：已恢复全部零件计入总成本。")

    def _on_batch_exclude_checked(self) -> None:
        self._batch_set_cost_inclusion(self._checked_drawing_nos, included=False)

    def _on_batch_include_checked(self) -> None:
        self._batch_set_cost_inclusion(self._checked_drawing_nos, included=True)

    def _on_batch_only_include_checked(self) -> None:
        self._only_include_drawings(self._checked_drawing_nos)

    def _create_scheme(
        self, name: str, excluded_drawing_nos: List[str], notes: str = ""
    ) -> CostingScheme:
        sch = CostingScheme(
            scheme_id=make_scheme_id(),
            name=name.strip(),
            excluded_drawing_nos=excluded_drawing_nos,
            notes=notes,
        )
        self._costing_schemes.append(sch)
        self._active_scheme_id = sch.scheme_id
        self._save_costing_schemes()
        self.recalculate()
        self.append_log(
            f"已新建并切换到核算方案「{sch.name}」（排除 {len(sch.excluded_drawing_nos)} 种零件）。"
        )
        return sch

    def _on_scheme_new_full(self) -> None:
        name, ok = QInputDialog.getText(
            self, "新建全套核算方案", "请输入方案名称（默认计入全部零件）：", text="新全套方案"
        )
        if not ok or not name.strip():
            return
        self._create_scheme(name.strip(), [])

    def _on_scheme_duplicate_current(self) -> None:
        cur = self._active_costing_scheme()
        name, ok = QInputDialog.getText(
            self, "复制当前核算方案", "请输入副本方案名称：", text=f"{cur.name} 副本"
        )
        if not ok or not name.strip():
            return
        self._create_scheme(name.strip(), list(cur.excluded_drawing_nos), notes=cur.notes)

    def _on_component_inclusion_toggled(self, module_name: str, include_all: bool) -> None:
        mod_key = (module_name or "未分组零件").strip() or "未分组零件"
        targets = {
            p.drawing_no
            for p in self._raw_parts
            if ((p.module or "未分组零件").strip() or "未分组零件") == mod_key
        }
        if not targets:
            return
        active = self._active_costing_scheme()
        excl = set(active.excluded_drawing_nos)
        if include_all:
            excl -= targets
        else:
            excl |= targets
        active.excluded_drawing_nos = sorted(excl)
        self._save_costing_schemes()
        self.recalculate()
        action_lbl = "全部计入" if include_all else "全部移出"
        self.append_log(
            f"方案「{active.name}」：组件「{mod_key}」（{len(targets)} 种零件）已设为{action_lbl}。"
        )

    def _on_scheme_new_from_components(self, included_module_names: List[str]) -> None:
        mod_set = {(m or "").strip() for m in included_module_names if (m or "").strip()}
        if not mod_set:
            QMessageBox.information(self, "无计入组件", "当前方案没有计入任何 BOM 组件，请先勾选至少一个组件。")
            return
        active_excl = set(self._active_costing_scheme().excluded_drawing_nos)
        keep_dnos = {
            p.drawing_no
            for p in self._raw_parts
            if (((p.module or "未分组零件").strip() or "未分组零件") in mod_set)
            and (p.drawing_no not in active_excl)
        }
        if not keep_dnos:
            QMessageBox.information(self, "无计入零件", "当前所选组件下没有计入报价的零件。")
            return
        name, ok = QInputDialog.getText(
            self,
            "按当前组件新建报价方案",
            f"将仅计入当前 {len(mod_set)} 个组件中的 {len(keep_dnos)} 种已计入零件，请输入新方案名称：",
            text="组件子集报价方案",
        )
        if not ok or not name.strip():
            return
        excluded = [p.drawing_no for p in self._raw_parts if p.drawing_no not in keep_dnos]
        self._create_scheme(name.strip(), excluded, notes="按 BOM 组件打包新建")

    def _on_scheme_new_from_checked(self) -> None:
        valid_dnos = {p.drawing_no for p in self._raw_parts}
        checked_valid = {d for d in self._checked_drawing_nos if d in valid_dnos}
        if not checked_valid:
            QMessageBox.information(
                self, "未勾选零件", "请先在左侧列表「选」列勾选要计入新方案的零件。"
            )
            return
        name, ok = QInputDialog.getText(
            self,
            "按勾选零件新建方案",
            f"将仅计入已勾选的 {len(checked_valid)} 种零件，请输入新方案名称：",
            text="勾选子集方案",
        )
        if not ok or not name.strip():
            return
        excluded = [
            p.drawing_no
            for p in self._raw_parts
            if p.drawing_no not in checked_valid
        ]
        self._create_scheme(name.strip(), excluded, notes="按勾选零件新建")

    def _on_scheme_rename_current(self) -> None:
        cur = self._active_costing_scheme()
        name, ok = QInputDialog.getText(
            self, "重命名当前方案", "请输入新的方案名称：", text=cur.name
        )
        if not ok or not name.strip():
            return
        cur.name = name.strip()
        self._save_costing_schemes()
        self.recalculate()
        self.append_log(f"当前核算方案已重命名为「{cur.name}」。")

    def _on_scheme_delete_current(self) -> None:
        if len(self._costing_schemes) <= 1:
            return
        cur = self._active_costing_scheme()
        ans = QMessageBox.question(
            self,
            "删除当前核算方案",
            f"确认删除核算方案「{cur.name}」吗？（不会删除任何零件数据）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._costing_schemes = [
            s for s in self._costing_schemes if s.scheme_id != cur.scheme_id
        ]
        self._active_scheme_id = self._costing_schemes[0].scheme_id
        self._save_costing_schemes()
        self.recalculate()
        self.append_log(f"已删除核算方案「{cur.name}」，当前切换至「{self._active_costing_scheme().name}」。")

    def _on_schemes_dialog_changed(
        self, schemes: List[CostingScheme], active_scheme_id: str
    ) -> None:
        if not schemes:
            return
        self._costing_schemes = [s.model_copy(deep=True) for s in schemes]
        valid_ids = {s.scheme_id for s in self._costing_schemes}
        self._active_scheme_id = (
            active_scheme_id if active_scheme_id in valid_ids else self._costing_schemes[0].scheme_id
        )
        self._save_costing_schemes()
        self.recalculate()

    def _open_costing_scheme_dialog(self) -> None:
        dlg = CostingSchemeCompareDialog(
            parts=self._raw_parts,
            purchased_items=self._purchased_items,
            rates=self._rates,
            audit_findings=self._audit_findings,
            review_overrides=self._part_reviews,
            project_name=self.project_name,
            schemes=self._costing_schemes,
            active_scheme_id=self._active_scheme_id,
            palette=self._theme_palette,
            parent=self,
        )
        dlg.schemes_changed.connect(self._on_schemes_dialog_changed)
        dlg.exec()
        dlg.deleteLater()

    def import_reviewed_excel(self, xlsx_path: Path) -> int:
        """Import a user-edited Master Excel workbook (including Sheet 7 equipment catalog), persist, and recalculate."""
        if not self._raw_parts:
            raise RuntimeError("请先载入项目后再导入已复审 Excel。")
        active_scheme = self._active_costing_scheme()
        baseline = analyze_project(
            self._raw_parts,
            self._purchased_items,
            self._rates,
            audit_findings=self._audit_findings,
            project_name=self.project_name,
            excluded_drawing_nos=active_scheme.excluded_drawing_nos,
            scheme_id=active_scheme.scheme_id,
            scheme_name=active_scheme.name,
        )
        imported, imported_catalog = import_reviewed_workbook_with_catalog(
            xlsx_path, base_parts=baseline.parts, rates=self._rates
        )
        if imported_catalog is not None:
            self._rates.equipment_catalog = imported_catalog
            self.rate_settings.load_rates(self._rates)
            self.review_panel.set_rates(self._rates)
            self._rates.save_all_presets(self.config_dir)
        self._part_reviews = imported
        save_part_reviews(self.config_dir / "part_reviews.json", self._part_reviews)
        if self._external_mode and self.export_dir is not None:
            self.export_dir.mkdir(parents=True, exist_ok=True)
            save_part_reviews(self.export_dir / "part_reviews.json", self._part_reviews)
        self._reviews_dirty = False
        self.recalculate()
        if self.result is not None and self.project_key:
            self.last_project_id = self.db.save_project_state(
                self.result,
                self._part_reviews,
                project_key=self.project_key,
                drawing_root_dir=self.drawing_root_dir,
                bom_path=self.bom_path,
                specs_dir=self.specs_dir,
                blueprints_dir=self.blueprints_dir,
            )
            self._refresh_library_dialog_if_open()
        self.append_log(f"已从 {xlsx_path.name} 导入 {len(imported)} 项复审调参并同步设备机时库。")
        return len(imported)

    # ------------------------------------------------------------------
    # View Refreshers
    # ------------------------------------------------------------------
    def _refresh_all_views(self) -> None:
        res = self.result
        if res is None:
            return

        vat_tag = "含税" if res.rates.include_vat else "未税"
        self.kpi_quote_title.setText(f"最终{vat_tag}总报价")
        self.kpi_quote_val.setText(f"¥{res.grand_total_quote:,.2f}")
        quote_sub = (
            f"{res.active_scheme_name} ({res.included_part_types}/{res.total_part_types}) | "
            f"单台 ¥{res.unit_machine_quote:,.0f}"
        )
        self.kpi_quote_sub.setText(quote_sub)
        self.kpi_quote_sub.setToolTip(
            f"核算方案：{res.active_scheme_name}（计入 {res.included_part_types} / 排除 {res.excluded_part_types} 种）\n"
            f"单台 ¥{res.unit_machine_quote:,.2f} | 直接成本 ¥{res.direct_cost_subtotal:,.2f}"
        )

        self.kpi_self_val.setText(f"¥{res.self_made_cost:,.2f}")
        self_sub = (
            f"计入{res.included_part_types}/排{res.excluded_part_types} | "
            f"材料 ¥{res.total_material_cost:,.0f} | "
            f"加工/焊 ¥{res.total_machining_cost + res.total_welding_cost:,.0f}"
        )
        self.kpi_self_sub.setText(self_sub)
        self.kpi_self_sub.setToolTip(
            f"核算方案：{res.active_scheme_name}（计入 {res.included_part_types} / 排除 {res.excluded_part_types} 种）\n"
            f"材料 ¥{res.total_material_cost:,.2f} | "
            f"加工/焊 ¥{res.total_machining_cost + res.total_welding_cost:,.2f} | "
            f"热/表 ¥{res.total_heat_treat_cost + res.total_surface_treat_cost:,.2f}"
        )

        self.kpi_pur_val.setText(f"¥{res.purchased_cost:,.2f}")
        pur_sub = f"共 {len(res.purchased_items)} 项外购/标准件 | 整机装配 ¥{res.final_assembly_cost:,.0f}"
        self.kpi_pur_sub.setText(pur_sub)
        self.kpi_pur_sub.setToolTip(pur_sub)

        self.kpi_hours_title.setText("总制造工时")
        self.kpi_hours_val.setText(f"{res.total_hours:,.1f} h")
        if res.total_part_types == 0 and not res.purchased_items:
            hours_sub = "暂无待加工零件"
        else:
            self_h = sum(p.total_process_hours for p in res.parts if p.included_in_cost)
            hours_sub = (
                f"自制加工 {self_h:.1f} h | 整机装配 {res.final_assembly_hours:.1f} h"
            )
        self.kpi_hours_sub.setText(hours_sub)
        self.kpi_hours_sub.setToolTip(hours_sub)

        self.kpi_review_val.setText(f"{res.reviewed_part_count} / {res.total_part_types} 已复审")
        rev_sub = f"已调整 {res.adjusted_part_count} | 存疑 {res.flagged_part_count}"
        self.kpi_review_sub.setText(rev_sub)
        self.kpi_review_sub.setToolTip(rev_sub)

        crit_n = sum(1 for f in res.audit_findings if f.severity == "CRITICAL")
        warn_n = sum(1 for f in res.audit_findings if f.severity == "WARNING")
        self.kpi_audit_val.setText(f"{len(res.audit_findings)} 项提示")
        audit_sub = f"严重 {crit_n} / 警告 {warn_n} | 净影响 {res.audit_total_financial_impact:+,.0f} 元"
        self.kpi_audit_sub.setText(audit_sub)
        self.kpi_audit_sub.setToolTip(audit_sub)

        self._sync_cost_scheme_combo()
        self._refresh_status_pills()
        self._refresh_empty_banner(res)
        self._populate_parts_table()
        if len(res.parts) > 30 and self.tabs.currentIndex() != 1:
            self._all_steps_dirty = True
        else:
            self.all_steps_widget.set_result(res)
            self._all_steps_dirty = False
        self.rate_settings.update_cost_summary(res)
        self.bom_quote_panel.set_result(res)
        if hasattr(self, "btn_include_all_quote"):
            excl = res.excluded_part_types
            self.btn_include_all_quote.setEnabled(True)
            self.btn_include_all_quote.setText(
                f"全部计入 (已排除 {excl})" if excl > 0 else "全部计入"
            )
        self._populate_audit_tab(res)
        self._populate_schedule_tab(res)
        self._populate_purchased_table(res.purchased_items)

    def _refresh_empty_banner(self, res: ProjectAnalysisResult) -> None:
        if not res.parts:
            base_msg = "当前项目暂无已识图或含 BOM 的零件，请先在工作台 1 完成 AI 识图或导入 BOM 后再同步计算工艺与成本"
            if self._skipped_unanalyzed_count > 0:
                base_msg += f"（已自动跳过 {self._skipped_unanalyzed_count} 项未识图空白图纸）"
            self.empty_parts_banner.setText(base_msg)
            self.empty_parts_banner.setVisible(True)
        elif self._skipped_unanalyzed_count > 0:
            self.empty_parts_banner.setText(
                f"已自动跳过 {self._skipped_unanalyzed_count} 项未识图且无 BOM 信息的空白图纸（避免产生虚假成本）"
            )
            self.empty_parts_banner.setVisible(True)
        else:
            self.empty_parts_banner.clear()
            self.empty_parts_banner.setVisible(False)

    def set_process_only_mode(self, enabled: bool) -> None:
        """Toggle process-only view hiding monetary columns and cost KPI cards."""
        flag = bool(enabled)
        self._process_only_mode = flag

        self.btn_process_only_mode.blockSignals(True)
        self.btn_process_only_mode.setChecked(flag)
        self.btn_process_only_mode.setText("显示成本报价" if flag else "仅看加工工艺")
        self.btn_process_only_mode.blockSignals(False)

        self.act_toggle_process_only.blockSignals(True)
        self.act_toggle_process_only.setChecked(flag)
        self.act_toggle_process_only.blockSignals(False)

        # Hide monetary columns: 综合工单价(8), 材料成本(9), 加工成本(10), 热/表处理(11), 单件总成本(12), 小计总成本(13)
        for col_i in (8, 9, 10, 11, 12, 13):
            self.parts_table.setColumnHidden(col_i, flag)

        # Hide cost KPI cards while preserving hours/review/audit cards
        show_cost_cards = not flag
        for card in (self._kpi_card_quote, self._kpi_card_self, self._kpi_card_pur):
            card.setVisible(show_cost_cards)

        self.review_panel.set_process_only_mode(flag)

    def _on_parts_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_parts_table:
            return
        col = item.column()
        dno = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
        if not dno:
            return
        if col == 0:
            if item.checkState() == Qt.CheckState.Checked:
                self._checked_drawing_nos.add(dno)
            else:
                self._checked_drawing_nos.discard(dno)
        elif col == 17:
            self._set_part_cost_inclusion(dno, item.checkState() == Qt.CheckState.Checked)

    def _on_select_all_parts(self) -> None:
        self._updating_parts_table = True
        try:
            for r in range(self.parts_table.rowCount()):
                it = self.parts_table.item(r, 0)
                if it is not None:
                    it.setCheckState(Qt.CheckState.Checked)
                    dno = str(it.data(Qt.ItemDataRole.UserRole) or "").strip()
                    if dno:
                        self._checked_drawing_nos.add(dno)
        finally:
            self._updating_parts_table = False

    def _on_deselect_all_parts(self) -> None:
        self._updating_parts_table = True
        try:
            for r in range(self.parts_table.rowCount()):
                it = self.parts_table.item(r, 0)
                if it is not None:
                    it.setCheckState(Qt.CheckState.Unchecked)
                    dno = str(it.data(Qt.ItemDataRole.UserRole) or "").strip()
                    if dno:
                        self._checked_drawing_nos.discard(dno)
        finally:
            self._updating_parts_table = False

    def selected_or_filtered_drawing_nos(self) -> List[str]:
        """Return checked drawing numbers if any, else all currently visible/filtered drawing numbers."""
        checked: List[str] = []
        visible: List[str] = []
        for r in range(self.parts_table.rowCount()):
            chk = self.parts_table.item(r, 0)
            dno_it = self.parts_table.item(r, 2)
            dno = str(
                (dno_it.data(Qt.ItemDataRole.UserRole) if dno_it else "")
                or (dno_it.text() if dno_it else "")
            ).strip()
            if not dno:
                continue
            visible.append(dno)
            if chk is not None and chk.checkState() == Qt.CheckState.Checked:
                checked.append(dno)
        if checked:
            return checked
        if self._checked_drawing_nos and self.result is not None:
            valid = [p.drawing_no for p in self.result.parts if p.drawing_no in self._checked_drawing_nos]
            if valid:
                return valid
        return visible

    def _apply_parts_status_cell(self, item: QTableWidgetItem, status: str) -> None:
        p = self._theme_palette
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

    def _apply_excluded_row_style(self, row: int, included: bool) -> None:
        pal = self._theme_palette
        for c in range(self.parts_table.columnCount()):
            if c in (0, 17):
                continue
            cell = self.parts_table.item(row, c)
            if cell is None:
                continue
            font = QFont(cell.font())
            if not included:
                font.setStrikeOut(8 <= c <= 13)
                cell.setFont(font)
                cell.setForeground(QColor(pal.text_disabled))
                cell.setToolTip("当前方案不计入总成本（仍保留独立工艺与参考成本）")
            else:
                font.setStrikeOut(False)
                cell.setFont(font)
                cell.setToolTip("")
                if c != 1:
                    cell.setForeground(QBrush())

    def _restyle_parts_table(self) -> None:
        """Update theme-dependent status cell colors and excluded-row styles in-place."""
        self._updating_parts_table = True
        try:
            for r in range(self.parts_table.rowCount()):
                st_item = self.parts_table.item(r, 1)
                if st_item is not None:
                    self._apply_parts_status_cell(st_item, st_item.text())
                inc_item = self.parts_table.item(r, 17)
                included = (
                    inc_item.checkState() == Qt.CheckState.Checked
                    if inc_item is not None
                    else True
                )
                self._apply_excluded_row_style(r, included)
        finally:
            self._updating_parts_table = False

    def _populate_parts_table(self) -> None:
        res = self.result
        if res is None:
            return
        prev_dno = self._selected_drawing_no
        kw = self.search_edit.text().strip().lower()
        cat_mode = self.cat_filter.currentText()
        rev_mode = self.review_status_filter.currentText()
        verified_only = self.verified_only_chk.isChecked()

        rev_map = {
            "仅待复审": "待复审",
            "仅存疑待核": "存疑待核",
            "仅已调整": "已调整",
            "仅已复审": "已复审",
        }
        want_status = rev_map.get(rev_mode)

        filtered: List[PartItem] = []
        for p in res.parts:
            if verified_only and not p.has_json_spec:
                continue
            if want_status and p.review_status != want_status:
                continue
            if rev_mode == "仅计入总成本" and not p.included_in_cost:
                continue
            if rev_mode == "仅不计入总成本" and p.included_in_cost:
                continue
            if cat_mode == "仅焊接父件" and not p.is_weldment_parent:
                continue
            if cat_mode == "仅子件/非焊接父件" and p.is_weldment_parent:
                continue
            if cat_mode in ("铸铁件", "钢件", "型材件") and p.category != cat_mode:
                continue
            if kw:
                hay = f"{p.drawing_no} {p.name} {p.module} {p.material} {p.route_summary} {p.features_summary}".lower()
                if kw not in hay:
                    continue
            filtered.append(p)

        self._updating_parts_table = True
        try:
            self.parts_table.setSortingEnabled(False)
            self.parts_table.setRowCount(len(filtered))
            batch_sets = res.rates.batch_sets

            for r, p in enumerate(filtered):
                chk_item = QTableWidgetItem()
                chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                chk_item.setCheckState(
                    Qt.CheckState.Checked if p.drawing_no in self._checked_drawing_nos else Qt.CheckState.Unchecked
                )
                chk_item.setData(Qt.ItemDataRole.UserRole, p.drawing_no)
                self.parts_table.setItem(r, 0, chk_item)

                st_item = QTableWidgetItem(p.review_status)
                self._apply_parts_status_cell(st_item, p.review_status)
                self.parts_table.setItem(r, 1, st_item)

                dno_item = QTableWidgetItem(p.drawing_no)
                dno_item.setData(Qt.ItemDataRole.UserRole, p.drawing_no)
                self.parts_table.setItem(r, 2, dno_item)
                self.parts_table.setItem(r, 3, QTableWidgetItem(p.name))
                total_qty = p.qty * batch_sets
                self.parts_table.setItem(r, 4, _NumericItem(str(total_qty), float(total_qty)))
                self.parts_table.setItem(r, 5, QTableWidgetItem(p.material))
                self.parts_table.setItem(r, 6, QTableWidgetItem(p.route_summary))
                tot_h = p.total_process_hours
                self.parts_table.setItem(r, 7, _NumericItem(f"{tot_h:.2f}", tot_h))
                mach_weld = p.machining_cost + p.welding_cost
                blended_rate = round(mach_weld / tot_h, 2) if tot_h > 0 else 0.0
                self.parts_table.setItem(r, 8, _NumericItem(f"{blended_rate:,.2f}", blended_rate))
                self.parts_table.setItem(r, 9, _NumericItem(f"{p.material_cost:,.2f}", p.material_cost))
                self.parts_table.setItem(r, 10, _NumericItem(f"{mach_weld:,.2f}", mach_weld))
                ht_sf = p.heat_treat_cost + p.surface_treat_cost
                self.parts_table.setItem(r, 11, _NumericItem(f"{ht_sf:,.2f}", ht_sf))
                self.parts_table.setItem(r, 12, _NumericItem(f"{p.unit_cost:,.2f}", p.unit_cost))
                self.parts_table.setItem(r, 13, _NumericItem(f"{p.batch_cost:,.2f}", p.batch_cost))
                self.parts_table.setItem(r, 14, QTableWidgetItem(p.module))
                self.parts_table.setItem(r, 15, _NumericItem(f"{p.effective_weight_kg:.2f}", p.effective_weight_kg))
                self.parts_table.setItem(r, 16, _NumericItem(f"{p.blank_weight_kg:.2f}", p.blank_weight_kg))

                inc_item = QTableWidgetItem()
                inc_item.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                inc_item.setCheckState(
                    Qt.CheckState.Checked if p.included_in_cost else Qt.CheckState.Unchecked
                )
                inc_item.setData(Qt.ItemDataRole.UserRole, p.drawing_no)
                inc_item.setToolTip(
                    "已计入当前核算方案总成本"
                    if p.included_in_cost
                    else "当前方案不计入总成本（仍保留独立工艺与参考成本）"
                )
                self.parts_table.setItem(r, 17, inc_item)
                if not p.included_in_cost:
                    self._apply_excluded_row_style(r, False)

            self.parts_table.setSortingEnabled(True)
            self.filter_count_lbl.setText(f"{len(filtered)} / {len(res.parts)} 项")

            target_row = 0 if filtered else -1
            if prev_dno:
                for row_i in range(self.parts_table.rowCount()):
                    it = self.parts_table.item(row_i, 2)
                    if it and (it.data(Qt.ItemDataRole.UserRole) or it.text()) == prev_dno:
                        target_row = row_i
                        break
            if target_row >= 0:
                self.parts_table.selectRow(target_row)
        finally:
            self._updating_parts_table = False

        self._sync_review_panel_from_selection(flush_pending=False)

    def _part_for_table_row(self, row: int) -> Optional[PartItem]:
        if self.result is None or not (0 <= row < self.parts_table.rowCount()):
            return None
        item = self.parts_table.item(row, 2)
        if item is None:
            return None
        dno = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
        return next((p for p in self.result.parts if p.drawing_no == dno), None)

    def build_parts_context_menu(self, row: int) -> Optional[QMenu]:
        """Build right-click context menu for a row in Tab 1 parts_table."""
        part = self._part_for_table_row(row)
        if part is None:
            return None
        pal = self._theme_palette
        fg = pal.text_secondary
        dis = pal.text_disabled
        menu = QMenu(self)

        act_ok = menu.addAction(
            make_icon("check", pal.kpi_success_fg, disabled_color=dis, size=14),
            "确认标记已复审",
        )
        act_ok.triggered.connect(lambda _c=False, dno=part.drawing_no: self._context_set_part_status(dno, "已复审"))

        act_flag = menu.addAction(
            make_icon("alert", pal.kpi_warn_fg, disabled_color=dis, size=14),
            "标记存疑待核",
        )
        act_flag.triggered.connect(lambda _c=False, dno=part.drawing_no: self._context_set_part_status(dno, "存疑待核"))

        act_reset = menu.addAction(
            make_icon("reset", fg, disabled_color=dis, size=14),
            "重置本件调参",
        )
        act_reset.triggered.connect(lambda _c=False, dno=part.drawing_no: self._on_part_override_reset(dno))

        menu.addSeparator()

        sub_inc = menu.addMenu("核算方案计入控制")
        if part.included_in_cost:
            act_toggle_one = sub_inc.addAction("本件不计入当前方案总成本")
            act_toggle_one.triggered.connect(
                lambda _c=False, dno=part.drawing_no: self._set_part_cost_inclusion(dno, False)
            )
        else:
            act_toggle_one = sub_inc.addAction("本件恢复计入当前方案总成本")
            act_toggle_one.triggered.connect(
                lambda _c=False, dno=part.drawing_no: self._set_part_cost_inclusion(dno, True)
            )
        sub_inc.addSeparator()
        sub_inc.addAction("将勾选零件不计入总成本").triggered.connect(self._on_batch_exclude_checked)
        sub_inc.addAction("将勾选零件恢复计入总成本").triggered.connect(self._on_batch_include_checked)
        sub_inc.addAction("仅计入勾选零件（其余排除）").triggered.connect(self._on_batch_only_include_checked)
        sub_inc.addAction("全部恢复计入总成本").triggered.connect(self._include_all_parts)
        sub_inc.addSeparator()
        sub_inc.addAction("按勾选零件新建核算方案...").triggered.connect(self._on_scheme_new_from_checked)

        menu.addSeparator()

        act_steps = menu.addAction(
            make_icon("layers", fg, disabled_color=dis, size=14),
            "在全工序明细中查看该零件",
        )
        act_steps.triggered.connect(lambda _c=False, dno=part.drawing_no: self._jump_to_tab2_for_part(dno))

        bp_path = str(part.upright_image or "").strip()
        has_bp = _is_safe_blueprint_file(bp_path)
        act_bp = menu.addAction(
            make_icon("external-link", fg, disabled_color=dis, size=14),
            "打开原蓝图文件",
        )
        act_bp.setEnabled(has_bp)
        act_bp.triggered.connect(lambda _c=False, pth=bp_path: self._open_blueprint_file(pth))

        act_copy = menu.addAction(
            make_icon("copy", fg, disabled_color=dis, size=14),
            "复制图号与名称",
        )
        act_copy.triggered.connect(
            lambda _c=False, text=f"{part.drawing_no} {part.name}": (
                QApplication.clipboard().setText(text) if QApplication.clipboard() else None
            )
        )
        return menu

    def _show_parts_context_menu(self, pos: QPoint) -> None:
        item = self.parts_table.itemAt(pos)
        row = item.row() if item is not None else self.parts_table.currentRow()
        if row >= 0:
            self.parts_table.selectRow(row)
        menu = self.build_parts_context_menu(row)
        if menu is not None:
            menu.exec(self.parts_table.viewport().mapToGlobal(pos))

    def _context_set_part_status(self, drawing_no: str, status: str) -> None:
        ov = self._part_reviews.get(drawing_no)
        ov = ov.model_copy(deep=True) if ov is not None else PartReviewOverride()
        ov.review_status = status  # type: ignore[assignment]
        self._part_reviews[drawing_no] = ov
        self._reviews_dirty = True
        self._selected_drawing_no = drawing_no
        self.recalculate()
        self.append_log(f"零件 {drawing_no} 已标记为「{status}」。")

    def _jump_to_tab2_for_part(self, drawing_no: str) -> None:
        self._navigate_to_tab(1)
        self.all_steps_widget.wc_filter.setCurrentIndex(0)
        self.all_steps_widget.equip_filter.setCurrentIndex(0)
        self.all_steps_widget.status_filter.setCurrentIndex(0)
        self.all_steps_widget.search_edit.setText(drawing_no)

    def _on_jump_to_part_from_tab2(self, drawing_no: str) -> None:
        self._navigate_to_tab(0)
        if not self.select_part_by_drawing_no(drawing_no):
            # Clear Tab 1 filters if target part was hidden
            self.search_edit.blockSignals(True)
            self.cat_filter.blockSignals(True)
            self.review_status_filter.blockSignals(True)
            self.verified_only_chk.blockSignals(True)
            try:
                self.search_edit.clear()
                self.cat_filter.setCurrentIndex(0)
                self.review_status_filter.setCurrentIndex(0)
                self.verified_only_chk.setChecked(False)
            finally:
                self.search_edit.blockSignals(False)
                self.cat_filter.blockSignals(False)
                self.review_status_filter.blockSignals(False)
                self.verified_only_chk.blockSignals(False)
            self._populate_parts_table()
            self.select_part_by_drawing_no(drawing_no)

    def select_part_by_drawing_no(self, drawing_no: str) -> bool:
        """Select a part row in Tab 1 by drawing_no and load it into the review panel."""
        for r in range(self.parts_table.rowCount()):
            it = self.parts_table.item(r, 2)
            if it and (it.data(Qt.ItemDataRole.UserRole) or it.text()) == drawing_no:
                self.parts_table.selectRow(r)
                self._sync_review_panel_from_selection()
                return True
        return False

    def jump_to_next_unreviewed(self) -> None:
        """Switch to Tab 1 and select the next unreviewed or flagged part."""
        if self.result is None:
            return
        self._navigate_to_tab(0)
        cur = self._selected_drawing_no or ""
        self._on_advance_next_unreviewed(cur)

    def _apply_parts_filter(self) -> None:
        self._populate_parts_table()

    def _selected_part(self) -> Optional[PartItem]:
        return self._part_for_table_row(self.parts_table.currentRow())

    def _on_part_row_selected(self) -> None:
        if self._updating_parts_table:
            return
        self._sync_review_panel_from_selection()

    def _sync_review_panel_from_selection(self, *, flush_pending: bool = True) -> None:
        part = self._selected_part()
        new_dno = part.drawing_no if part is not None else None
        prev_panel_dno = self.review_panel.current_drawing_no()

        if flush_pending and prev_panel_dno is not None and prev_panel_dno != new_dno:
            pending = self.review_panel.collect_pending_edit()
            if pending is not None:
                old_dno, old_ov = pending
                if old_ov.is_empty_default():
                    self._part_reviews.pop(old_dno, None)
                else:
                    self._part_reviews[old_dno] = old_ov
                self._reviews_dirty = True
                self._selected_drawing_no = new_dno
                self.recalculate()
                return

        if part is None:
            self._selected_drawing_no = None
            self.review_panel.set_part(None, None, self._rates)
            self._sync_library_dialog_target(None)
            return
        self._selected_drawing_no = part.drawing_no
        self.review_panel.set_part(part, self._part_reviews.get(part.drawing_no), self._rates)
        self._sync_library_dialog_target(part)

    def _sync_library_dialog_target(self, part: Optional[PartItem]) -> None:
        dlg = self._project_library_dialog
        if dlg is not None:
            dlg.set_current_context(
                current_project_key=self.project_key,
                target_part=part,
            )

    def _on_toggle_quote_aux(self, checked: bool) -> None:
        self.bom_quote_panel.set_aux_panel_visible(bool(checked))
        self._sync_quote_scheme_toolbar_placement()

    def _on_quote_aux_visibility_changed(self, visible: bool) -> None:
        self.btn_toggle_quote_aux.blockSignals(True)
        try:
            self.btn_toggle_quote_aux.setChecked(bool(visible))
        finally:
            self.btn_toggle_quote_aux.blockSignals(False)
        self._sync_quote_scheme_toolbar_placement()

    def _on_quick_quote_rates_changed(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        updated = self._rates.model_copy(deep=True)
        try:
            if "batch_sets" in payload:
                val = int(payload["batch_sets"])
                updated.batch_sets = max(1, min(9999, val))
            if "final_assembly_hours_per_set" in payload:
                val_f = float(payload["final_assembly_hours_per_set"])
                if not math.isfinite(val_f):
                    return
                updated.final_assembly_hours_per_set = max(0.0, min(5000.0, val_f))
            if "overhead_pct" in payload:
                val_f = float(payload["overhead_pct"])
                if not math.isfinite(val_f):
                    return
                updated.overhead_pct = max(0.0, min(100.0, val_f))
            if "profit_pct" in payload:
                val_f = float(payload["profit_pct"])
                if not math.isfinite(val_f):
                    return
                updated.profit_pct = max(0.0, min(100.0, val_f))
            if "vat_pct" in payload:
                val_f = float(payload["vat_pct"])
                if not math.isfinite(val_f):
                    return
                updated.vat_pct = max(0.0, min(50.0, val_f))
            if "include_vat" in payload:
                updated.include_vat = bool(payload["include_vat"])
        except (TypeError, ValueError) as exc:
            logger.warning("Ignoring invalid quick quote rate payload %r: %s", payload, exc)
            return

        self._rates = updated
        self._syncing_quick_rates = True
        try:
            self.rate_settings.load_rates(
                self._rates,
                defer_tables=(self._embedded and self._shell_section != "master"),
            )
            self.review_panel.set_rates(self._rates)
            self.recalculate()
            if self._embedded:
                self.rate_settings.rates_changed.emit(self._rates.model_copy(deep=True))
        finally:
            self._syncing_quick_rates = False

    def _is_cost_chart_visible(self) -> bool:
        return (
            self.tabs.currentIndex() == 3
            and hasattr(self, "bom_quote_panel")
            and self.bom_quote_panel.detail_tabs.currentIndex() == 1
        )

    def _on_bom_detail_tab_changed(self, idx: int) -> None:
        if idx == 1 and self._is_cost_chart_visible() and self._cost_chart_dirty and self.result is not None:
            self.cost_charts.update_chart(self.result)
            self._cost_chart_dirty = False

    def _on_tab_changed(self, tab_index: int) -> None:
        if self._shell_chrome_compact and not self.tabs.isTabVisible(tab_index):
            target_sec = self._section_for_tab_index(tab_index)
            self.set_shell_section(target_sec)
            self.shell_section_requested.emit(target_sec)
        if self._shell_chrome_compact:
            if self._shell_section == "process":
                self.compact_summary_bar.setVisible(True)
            else:
                self.compact_summary_bar.setVisible(False)
            self._sync_quote_scheme_toolbar_placement()
        if tab_index == 2:
            self.rate_settings.ensure_tables_populated()
        if self.result is None:
            return
        if tab_index != 0:
            self.review_panel.flush_pending_edits()
        if tab_index == 1 and self._all_steps_dirty:
            self.all_steps_widget.set_result(self.result)
            self._all_steps_dirty = False
        elif tab_index == 3 and self._cost_chart_dirty and self._is_cost_chart_visible():
            self.cost_charts.update_chart(self.result)
            self._cost_chart_dirty = False
        elif tab_index == 4 and self.tabs.isTabVisible(4) and self._schedule_chart_dirty:
            self.schedule_charts.update_chart(self.result)
            self._schedule_chart_dirty = False

    def _populate_audit_tab(self, res: ProjectAnalysisResult) -> None:
        if self._is_cost_chart_visible():
            self.cost_charts.update_chart(res)
            self._cost_chart_dirty = False
        else:
            self._cost_chart_dirty = True

        pal = self._theme_palette
        self.audit_table.setRowCount(len(res.audit_findings))
        for r, f in enumerate(res.audit_findings):
            sev_item = QTableWidgetItem(f.severity)
            sev_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if f.severity == "CRITICAL":
                sev_item.setForeground(QColor(pal.kpi_danger_fg))
            elif f.severity == "WARNING":
                sev_item.setForeground(QColor(pal.kpi_warn_fg))
            else:
                sev_item.setForeground(QColor(pal.info_text))
            self.audit_table.setItem(r, 0, sev_item)
            self.audit_table.setItem(r, 1, QTableWidgetItem(f.drawing_no))
            self.audit_table.setItem(r, 2, QTableWidgetItem(f.category))
            self.audit_table.setItem(r, 3, QTableWidgetItem(f.description))
            imp_item = _NumericItem(f"{f.financial_impact_rmb:+,.2f}", f.financial_impact_rmb)
            if f.financial_impact_rmb > 0:
                imp_item.setForeground(QColor(pal.kpi_danger_fg))
            elif f.financial_impact_rmb < 0:
                imp_item.setForeground(QColor(pal.kpi_success_fg))
            self.audit_table.setItem(r, 4, imp_item)

        self.audit_summary_lbl.setText(
            f"原表错漏校验清单：共检出 {len(res.audit_findings)} 项，"
            f"原表漏算/多算净额影响 {res.audit_total_financial_impact:+,.2f} 元"
        )

    def _populate_schedule_tab(self, res: ProjectAnalysisResult) -> None:
        if self.tabs.currentIndex() == 4 and self.tabs.isTabVisible(4):
            self.schedule_charts.update_chart(res)
            self._schedule_chart_dirty = False
        else:
            self._schedule_chart_dirty = True

        pal = self._theme_palette
        self.wc_load_table.setRowCount(len(res.workcenter_loads))
        for r, w in enumerate(res.workcenter_loads):
            vals = [
                w.workcenter,
                f"{w.total_hours:.1f}",
                str(w.machine_count),
                f"{w.effective_daily_capacity_h:.1f}",
                f"{w.load_days:.2f}",
                f"{w.utilization_pct:.1f}%",
                "瓶颈工种" if w.is_bottleneck else "正常",
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (1, 2, 3, 4, 5):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if w.is_bottleneck:
                    item.setForeground(QColor(pal.kpi_danger_fg))
                self.wc_load_table.setItem(r, c, item)

        self.stage_table.setRowCount(len(res.schedule_stages))
        for r, st in enumerate(res.schedule_stages):
            vals = [
                f"阶段 {st.stage_no}",
                st.name,
                f"D{st.start_day:.1f}",
                f"{st.duration_days:.1f}",
                f"D{st.end_day:.1f}",
                st.description,
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c in (2, 3, 4):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if st.is_critical and c in (0, 1):
                    item.setForeground(QColor(pal.critical_stage_fg))
                self.stage_table.setItem(r, c, item)

    def _populate_purchased_table(self, items: List[PurchasedItem]) -> None:
        self._updating_purchased_table = True
        try:
            self.purchased_table.setRowCount(len(items))
            for r, it in enumerate(items):
                row_vals = [
                    it.code,
                    it.name,
                    it.spec,
                    it.category,
                    str(it.qty),
                    f"{it.unit_price_rmb:.2f}",
                    f"{it.total_price_rmb:.2f}",
                    f"{it.lead_days:.1f}",
                    it.supplier_note,
                ]
                for c, txt in enumerate(row_vals):
                    cell = QTableWidgetItem(txt)
                    if c in (4, 5, 6, 7):
                        cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if c == 6:
                        cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.purchased_table.setItem(r, c, cell)
            tot_set = sum(i.total_price_rmb for i in items)
            batch_tot = tot_set * self._rates.batch_sets
            self.purchased_total_lbl.setText(
                f"外购件合计：单台 ¥{tot_set:,.2f} | 批次({self._rates.batch_sets}台) ¥{batch_tot:,.2f}"
            )
        finally:
            self._updating_purchased_table = False

    # ------------------------------------------------------------------
    # Review & Inline Editing Handlers
    # ------------------------------------------------------------------
    def _on_menu_confirm_next(self) -> None:
        self._navigate_to_tab(0)
        self.review_panel.confirm_and_next()

    def _on_menu_flag_current(self) -> None:
        self._navigate_to_tab(0)
        self.review_panel.mark_flagged()

    def _on_menu_reset_current(self) -> None:
        self._navigate_to_tab(0)
        self.review_panel.reset_part_override()

    def _on_part_override_updated(self, drawing_no: str, override: PartReviewOverride) -> None:
        prev_status = (
            self._part_reviews[drawing_no].review_status
            if drawing_no in self._part_reviews
            else "待复审"
        )
        if override.is_empty_default():
            self._part_reviews.pop(drawing_no, None)
        else:
            self._part_reviews[drawing_no] = override
        self._reviews_dirty = True
        self._selected_drawing_no = drawing_no
        self.recalculate()
        if override.review_status != prev_status:
            self.append_log(f"零件 {drawing_no} 复审状态更新为「{override.review_status}」。")

    def _on_part_override_reset(self, drawing_no: str) -> None:
        self._part_reviews.pop(drawing_no, None)
        self._reviews_dirty = True
        self._selected_drawing_no = drawing_no
        self.recalculate()
        self.append_log(f"零件 {drawing_no} 已重置全部人工调参。")

    def _on_advance_next_unreviewed(self, current_dno: str) -> None:
        if self.result is None:
            return
        row_dnos: List[str] = []
        for r in range(self.parts_table.rowCount()):
            it = self.parts_table.item(r, 2)
            if it:
                row_dnos.append(str(it.data(Qt.ItemDataRole.UserRole) or it.text()))
        if not row_dnos:
            return

        by_dno = {p.drawing_no: p for p in self.result.parts}
        start_idx = row_dnos.index(current_dno) + 1 if current_dno in row_dnos else 0
        ordered = row_dnos[start_idx:] + row_dnos[:start_idx]

        for cand in ordered:
            p = by_dno.get(cand)
            if p is not None and p.review_status in ("待复审", "存疑待核"):
                self.select_part_by_drawing_no(cand)
                return
        if ordered:
            self.select_part_by_drawing_no(ordered[0])

    def _on_flat_step_edited(self, drawing_no: str, step_index: int, updated_step: ProcessStep) -> None:
        if self.result is None:
            return
        part = next((p for p in self.result.parts if p.drawing_no == drawing_no), None)
        if part is None or not (0 <= step_index < len(part.process_steps)):
            return

        ov = self._part_reviews.get(drawing_no)
        ov = ov.model_copy(deep=True) if ov is not None else PartReviewOverride()
        steps = [s.model_copy(deep=True) for s in part.process_steps]
        old_step_type = steps[step_index].step_type

        steps[step_index] = updated_step.model_copy(deep=True)
        ov.custom_steps = steps
        if updated_step.step_type == "subcontract_ht" and updated_step.fixed_cost_rmb is not None:
            ov.heat_treat_cost_override = None
        elif updated_step.step_type == "subcontract_sf" and updated_step.fixed_cost_rmb is not None:
            ov.surface_treat_cost_override = None
        elif old_step_type == "subcontract_ht" and not any(s.step_type == "subcontract_ht" for s in steps):
            ov.heat_treat_cost_override = 0.0
        elif old_step_type == "subcontract_sf" and not any(s.step_type == "subcontract_sf" for s in steps):
            ov.surface_treat_cost_override = 0.0

        if ov.review_status != "存疑待核":
            ov.review_status = "已调整"

        self._part_reviews[drawing_no] = ov
        self._reviews_dirty = True
        self.recalculate()

    def _on_rates_changed(self, cfg: ShopRatesConfig) -> None:
        if self._syncing_quick_rates:
            return
        prev_name = self._rates.preset_name
        self._rates = cfg
        self.review_panel.set_rates(cfg)
        self._sync_rate_profile_combo(cfg.preset_name)
        self.recalculate()
        if cfg.preset_name != prev_name:
            self.append_log(f"已切换基础费率方案：{cfg.preset_name}")
        else:
            self.append_log("基础参数预置已更新并重新核算总成本。")

    def _restore_recalc_button_label(self) -> None:
        if hasattr(self, "btn_recalc") and shiboken6.isValid(self.btn_recalc):
            self.btn_recalc.setText("重新计算")

    def _on_recalc_clicked(self) -> None:
        flushed = False
        if hasattr(self, "review_panel") and shiboken6.isValid(self.review_panel):
            flushed = bool(self.review_panel.flush_pending_edits())

        prev_rates = self._rates
        try:
            self._rates = self.rate_settings.collect_rates()
            self.review_panel.set_rates(self._rates)
            self._sync_rate_profile_combo(self._rates.preset_name)
        except ValueError as exc:
            QMessageBox.warning(self, "基础参数校验失败", str(exc))
            return

        rates_changed = self._rates.model_dump() != prev_rates.model_dump()
        if self._embedded:
            self._recalc_synced_this_click = False
            self.recalc_sync_requested.emit()

        if not self._recalc_synced_this_click and (not flushed or rates_changed):
            self.recalculate()
        self._recalc_synced_this_click = False

        if self.result is None or (not self._raw_parts and not self.result.parts):
            empty_msg = "暂无可计算的已识图零件，请先在「蓝图SW」完成识图或导入 BOM"
            self.statusBar().showMessage(empty_msg)
            if self._shell_chrome_compact:
                self.shell_status_text_changed.emit(empty_msg)
            QMessageBox.information(
                self,
                "暂无可计算零件",
                "当前项目尚未同步到已识图零件，请先在「蓝图SW」完成识图，或点击「导入」加载 BOM Excel 后再重新计算。",
            )
            return

        n_parts = self.result.total_part_types
        hrs = self.result.total_hours
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.append_log(
            f"已完成重新计算：{n_parts} 种零件 · 总工时 {hrs:.1f} h · 最终总报价 ¥{self.result.grand_total_quote:,.2f}"
        )
        self.statusBar().showMessage(f"已于 {ts} 重新计算（{n_parts} 种零件 · {hrs:.1f} h）", 4000)
        if self._shell_chrome_compact:
            self.shell_status_text_changed.emit(
                f"已重算 ({ts}) · 方案: {self.result.active_scheme_name} "
                f"({self.result.included_part_types}/{n_parts}) | "
                f"复审: {self.result.reviewed_part_count}/{n_parts}"
            )
        self.btn_recalc.setText(f"已重算 ({n_parts}件)")
        self._recalc_feedback_timer.start(1800)

    def _on_export_bundle_triggered(self) -> None:
        self.rate_settings._on_export_bundle_clicked()

    def _on_import_bundle_triggered(self) -> None:
        self.rate_settings._on_import_bundle_clicked()

    def _on_purchased_item_edited(self, item: QTableWidgetItem) -> None:
        if self._updating_purchased_table:
            return
        r = item.row()
        if not (0 <= r < len(self._purchased_items)):
            return
        target = self._purchased_items[r]
        col = item.column()
        txt = item.text().strip()
        try:
            if col == 0:
                target.code = txt or target.code
            elif col == 1:
                target.name = txt or target.name
            elif col == 2:
                target.spec = txt
            elif col == 3:
                target.category = txt
            elif col == 4:
                val = int(float(txt))
                if val < 1:
                    raise ValueError("数量必须 >= 1")
                target.qty = val
            elif col == 5:
                val = float(txt)
                if val < 0:
                    raise ValueError("单价不能为负")
                target.unit_price_rmb = val
            elif col == 7:
                val = float(txt)
                if val < 0:
                    raise ValueError("采购周期不能为负")
                target.lead_days = val
            elif col == 8:
                target.supplier_note = txt
            target.recompute_total()
            self.recalculate()
        except ValueError as exc:
            QMessageBox.warning(self, "输入无效", f"请输入有效数值：{exc}")
            self._populate_purchased_table(self._purchased_items)

    def _on_add_purchased_item(self) -> None:
        idx = len(self._purchased_items) + 1
        new_item = PurchasedItem(
            code=f"PUR-{idx:03d}",
            name="新增外购件",
            spec="请填写规格型号",
            category="外购件",
            qty=1,
            unit_price_rmb=100.0,
            total_price_rmb=100.0,
            lead_days=3.0,
            supplier_note="用户新增",
        )
        self._purchased_items.append(new_item)
        self.recalculate()

    def _on_del_purchased_item(self) -> None:
        row = self.purchased_table.currentRow()
        if 0 <= row < len(self._purchased_items):
            self._purchased_items.pop(row)
            self.recalculate()

    def _on_save_purchased_bom(self) -> None:
        try:
            target = self.config_dir / "purchased_bom.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = [item.model_dump() for item in self._purchased_items]
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self.append_log(f"外购件与标准件清单已保存：{target}")
            QMessageBox.information(self, "保存成功", f"外购件与标准件清单已保存至:\n{target}")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", f"保存外购清单失败:\n{exc}")

    def _on_reset_purchased_bom(self) -> None:
        self._purchased_items = default_z25_purchased_items()
        self.recalculate()
        self.append_log("已恢复默认外购件与标准件清单。")

    # ------------------------------------------------------------------
    # Toolbar / Menu Actions, External Open, Exports & About
    # ------------------------------------------------------------------
    def _open_blueprint_file(self, bp_path: str) -> bool:
        """Open a validated local blueprint image/PDF file via OS default viewer (never executables or UNC)."""
        if not _is_safe_blueprint_file(bp_path):
            msg = f"已拦截不受支持的蓝图文件路径：{bp_path or '(空)'}"
            self.append_log(f"[安全拦截] {msg}")
            QMessageBox.warning(
                self,
                "拒绝打开不安全路径",
                f"仅允许打开本地图片或 PDF 蓝图文件（.png/.jpg/.bmp/.webp/.tif/.gif/.pdf）：\n{bp_path}",
            )
            return False
        resolved = str(Path(bp_path).resolve())
        try:
            open_path_in_os(resolved)
            return True
        except OSError as exc:
            self.append_log(f"[打开失败] 原蓝图文件 ({resolved}): {exc}")
            QMessageBox.warning(self, "无法打开文件", f"无法打开原蓝图文件：\n{resolved}\n\n{exc}")
            return False

    def _open_directory(self, target_dir: Path, label: str) -> bool:
        """Open a verified local directory in the system file explorer."""
        raw = str(target_dir)
        if not raw or "\x00" in raw or raw.startswith(("\\\\", "//", "\\/", "/\\")):
            QMessageBox.warning(self, "拒绝打开目录", f"不支持打开非本地目录路径：\n{target_dir}")
            return False
        if not target_dir.is_dir():
            QMessageBox.warning(self, "目录不存在", f"{label}不存在：\n{target_dir}")
            return False
        try:
            open_path_in_os(target_dir.resolve())
            return True
        except OSError as exc:
            self.append_log(f"[打开失败] {label} ({target_dir}): {exc}")
            QMessageBox.warning(self, "无法打开目录", f"无法打开 {label}：\n{target_dir}\n\n{exc}")
            return False

    def _on_open_export_dir(self) -> None:
        try:
            self.export_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "无法创建目录", f"无法访问导出目录：\n{self.export_dir}\n\n{exc}")
            return
        self._open_directory(self.export_dir, "导出目录")

    def _should_auto_check_updates(self) -> bool:
        return (
            not self._embedded
            and bool(self._ui_prefs.auto_check_updates)
            and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
        )

    def _start_silent_update_check(self) -> None:
        if self._shutdown_done or self._embedded or not shiboken6.isValid(self):
            return
        if not self._ui_prefs.auto_check_updates:
            return
        if (
            self._update_check_worker is not None
            and shiboken6.isValid(self._update_check_worker)
            and self._update_check_worker.isRunning()
        ):
            return
        worker = UpdateCheckWorker(
            current_version=__version__,
            source=self._ui_prefs.update_source,
            relay_url=self._ui_prefs.update_relay_url,
            include_prereleases=self._ui_prefs.include_prereleases,
            parent=None,
        )
        worker.finished_result.connect(self._on_silent_update_check_result)
        worker.failed.connect(self._on_silent_update_check_failed)
        self._update_check_worker = worker
        worker.start()

    def _refresh_update_notice_button(self) -> None:
        if not hasattr(self, "btn_update_notice") or not shiboken6.isValid(self.btn_update_notice):
            return
        if self._embedded or not isinstance(self._last_update_check_result, dict):
            self.btn_update_notice.setVisible(False)
            return
        res = self._last_update_check_result
        latest = res.get("latest")
        if (
            bool(res.get("ok"))
            and bool(res.get("has_update"))
            and isinstance(latest, QuoteUpdateInfo)
        ):
            ignored = self._ui_prefs.ignored_update_version.strip()
            if ignored and normalize_version(ignored) == normalize_version(latest.version):
                self.btn_update_notice.setVisible(False)
                return
            self.btn_update_notice.setText(f"发现新版本 v{latest.version}")
            self.btn_update_notice.setVisible(True)
        else:
            self.btn_update_notice.setVisible(False)

    def _on_silent_update_check_result(self, result: dict) -> None:
        if self._shutdown_done or not shiboken6.isValid(self):
            return
        self._last_update_check_result = result
        self._refresh_update_notice_button()
        msg = str(result.get("message") or "").strip()
        if msg:
            self.append_log(f"[更新检查] {msg}")

    def _on_silent_update_check_failed(self, err_msg: str) -> None:
        if self._shutdown_done or not shiboken6.isValid(self):
            return
        logger.warning("Silent update check failed: %s", err_msg)
        self.append_log(f"[更新检查失败] {err_msg}")

    def _apply_update_prefs(self, updates: dict) -> None:
        self._ui_prefs = UiPrefs(
            theme=self._ui_prefs.theme,
            show_kpi_strip=self._ui_prefs.show_kpi_strip,
            show_log_drawer=self._ui_prefs.show_log_drawer,
            sync_drawing_folder_docs=self._ui_prefs.sync_drawing_folder_docs,
            active_db_path=self._ui_prefs.active_db_path,
            update_source=str(updates.get("update_source", self._ui_prefs.update_source)),
            update_relay_url=str(updates.get("update_relay_url", self._ui_prefs.update_relay_url)),
            auto_check_updates=bool(updates.get("auto_check_updates", self._ui_prefs.auto_check_updates)),
            include_prereleases=bool(updates.get("include_prereleases", self._ui_prefs.include_prereleases)),
            ignored_update_version=str(updates.get("ignored_update_version", self._ui_prefs.ignored_update_version)),
        ).sanitized()
        self._persist_ui_prefs()
        self._refresh_update_notice_button()

    def _show_update_dialog(self) -> None:
        dlg = UpdateDialog(
            current_version=__version__,
            update_source=self._ui_prefs.update_source,
            update_relay_url=self._ui_prefs.update_relay_url,
            auto_check_updates=self._ui_prefs.auto_check_updates,
            include_prereleases=self._ui_prefs.include_prereleases,
            ignored_update_version=self._ui_prefs.ignored_update_version,
            initial_result=self._last_update_check_result,
            on_prefs_changed=self._apply_update_prefs,
            palette=self._theme_palette,
            parent=self,
        )
        dlg.exec()
        if dlg._last_result is not None:
            self._last_update_check_result = dlg._last_result
            self._refresh_update_notice_button()

    def _show_about_dialog(self) -> None:
        QMessageBox.about(
            self,
            "关于 MfgProcessQuoteStudio",
            f"<b>MfgProcessQuoteStudio v{__version__}</b><br><br>"
            "制造工艺复审、成本核算与生产排程分析工作台。<br>"
            "支持双轨存储（本地设备零件 SQLite 主库 + 图纸目录 _工艺文档 伴生文档）、"
            "多项目台账与报价快照、跨项目历史工艺复用、4 套工业 CAD 主题及 8 工作表 Excel 往返协同。",
        )

    # ------------------------------------------------------------------
    # Dual-Track Companion Docs, Drawing Folder & Database Lifecycle
    # ------------------------------------------------------------------
    def _refresh_library_dialog_if_open(self) -> None:
        dlg = self._project_library_dialog
        if dlg is None:
            return
        dlg.set_current_context(
            current_project_key=self.project_key,
            target_part=self._selected_part(),
        )
        dlg.set_database(self.db)

    def open_project_library(
        self,
        *,
        tab_index: int = 0,
        target_part: Optional[PartItem] = None,
        show: bool = True,
    ) -> ProjectLibraryDialog:
        """Create or reveal the ProjectLibraryDialog synchronized with the active database and selection."""
        part_ctx = target_part if target_part is not None else self._selected_part()
        dlg = self._project_library_dialog
        if dlg is None:
            dlg = ProjectLibraryDialog(
                self.db,
                current_project_key=self.project_key,
                target_part=part_ctx,
                palette=self._theme_palette,
                parent=self,
            )
            dlg.project_open_requested.connect(self._on_library_open_project)
            dlg.open_companion_dir_requested.connect(self._on_library_open_companion_dir)
            dlg.save_snapshot_requested.connect(self._on_library_save_snapshot)
            dlg.apply_history_steps_requested.connect(self._on_library_apply_history_steps)
            dlg.db_create_requested.connect(self._on_db_create_clicked)
            dlg.db_open_requested.connect(self._on_db_open_clicked)
            dlg.db_import_requested.connect(self._on_db_import_clicked)
            dlg.db_export_requested.connect(self._on_db_export_clicked)
            dlg.db_save_requested.connect(self._on_db_save_clicked)
            self._project_library_dialog = dlg
        else:
            dlg.set_current_context(
                current_project_key=self.project_key,
                target_part=part_ctx,
            )
            dlg.set_database(self.db)
            dlg.apply_theme(self._theme_palette)

        if tab_index == 1:
            dlg.open_history_tab_for_part(part_ctx)
        else:
            dlg.tabs.setCurrentIndex(0)

        if show:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        return dlg

    def _on_reuse_history_for_part(self, drawing_no: str) -> None:
        part = None
        if self.result is not None:
            part = next((p for p in self.result.parts if p.drawing_no == drawing_no), None)
        self.open_project_library(tab_index=1, target_part=part, show=True)

    def _on_reuse_history_menu(self) -> None:
        self.open_project_library(tab_index=1, target_part=self._selected_part(), show=True)

    def _on_library_open_project(self, bom_str: str, specs_str: str, bp_str: str) -> None:
        try:
            bom_p = _validate_local_project_path(
                bom_str, expect_file=True, required_suffix=".xlsx"
            )
            specs_p: Optional[Path] = None
            if str(specs_str or "").strip():
                try:
                    specs_p = _validate_local_project_path(specs_str, expect_file=False)
                except FileNotFoundError:
                    specs_p = None

            bp_p: Optional[Path] = None
            if str(bp_str or "").strip():
                try:
                    bp_p = _validate_local_project_path(bp_str, expect_file=False)
                except FileNotFoundError:
                    bp_p = None
        except FileNotFoundError as exc:
            QMessageBox.warning(self, "BOM 文件不存在", f"未找到该项目的本地 BOM 文件：\n{exc}")
            return
        except ValueError as exc:
            self.append_log(f"[安全拦截] 打开台账项目路径无效：{exc}")
            QMessageBox.warning(self, "拒绝打开不安全路径", f"台账中记录的路径不安全或格式无效：\n{exc}")
            return

        try:
            self.load_project(bom_p, specs_p, bp_p)
            if self._project_library_dialog is not None:
                self._project_library_dialog.accept()
        except Exception as exc:
            self.append_log(f"[打开台账项目失败] {exc}")
            QMessageBox.critical(self, "打开项目失败", f"载入所选项目失败：\n{exc}")

    def _on_library_open_companion_dir(self, root_str: str) -> None:
        try:
            docs_dir = companion_docs_dir(Path(root_str))
        except ValueError as exc:
            QMessageBox.warning(self, "路径无效", str(exc))
            return
        self._open_directory(docs_dir, f"{COMPANION_DOCS_DIRNAME} 目录")

    def _on_open_current_companion_docs_dir(self) -> None:
        if self.drawing_root_dir is None:
            QMessageBox.information(self, "尚未载入项目", "请先载入项目后再打开图纸目录 _工艺文档。")
            return
        try:
            docs_dir = companion_docs_dir(self.drawing_root_dir)
        except ValueError as exc:
            QMessageBox.warning(self, "路径无效", str(exc))
            return
        if not docs_dir.is_dir():
            if self.result is not None and self._sync_companion_docs:
                try:
                    synced = sync_companion_docs(
                        self.drawing_root_dir,
                        self.result,
                        self._part_reviews,
                        bom_path=self.bom_path,
                        specs_dir=self.specs_dir,
                        blueprints_dir=self.blueprints_dir,
                    )
                    self.last_companion_docs_dir = synced["docs_dir"]
                except (PermissionError, OSError, ValueError) as exc:
                    QMessageBox.warning(self, "无法同步目录", f"无法创建工艺文档目录：\n{exc}")
                    return
            else:
                QMessageBox.information(
                    self,
                    "尚未生成工艺文档",
                    f"图纸目录下尚未生成 {COMPANION_DOCS_DIRNAME}：\n{docs_dir}\n\n请先点击「保存复审」或「立即同步工艺文档到图纸目录」。",
                )
                return
        self._open_directory(docs_dir, f"{COMPANION_DOCS_DIRNAME} 目录")

    def _on_sync_companion_docs_now(self) -> None:
        res = self._require_result()
        if res is None:
            return
        if self.drawing_root_dir is None:
            QMessageBox.warning(self, "无关联图纸目录", "当前项目未关联有效的本地图纸目录。")
            return
        try:
            self.review_panel.flush_pending_edits()
            synced = sync_companion_docs(
                self.drawing_root_dir,
                self.result or res,
                self._part_reviews,
                bom_path=self.bom_path,
                specs_dir=self.specs_dir,
                blueprints_dir=self.blueprints_dir,
            )
            self.last_companion_docs_dir = synced["docs_dir"]
            self._refresh_status_pills()
            self.append_log(f"已手动同步工艺文档至：{synced['docs_dir']}")
            QMessageBox.information(
                self,
                "工艺文档同步完成",
                f"已将清单、复审调参及全部零件工艺过程卡写入：\n{synced['docs_dir']}",
            )
        except (PermissionError, OSError, ValueError) as exc:
            self.append_log(f"[同步失败] {exc}")
            QMessageBox.critical(self, "同步失败", f"同步工艺文档到图纸目录失败：\n{exc}")

    def _on_save_snapshot_prompt(self) -> None:
        if self._require_result() is None:
            return
        default_label = f"报价快照 {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"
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
            "请输入快照备注（可留空）：",
            text="",
        )
        if not ok_notes:
            return
        self._on_library_save_snapshot(label.strip(), notes.strip())

    def _on_library_save_snapshot(self, label: str, notes: str) -> None:
        if self._require_result() is None:
            return
        try:
            self.save_all_reviews_and_rates(snapshot_label=label, snapshot_notes=notes)
            self.statusBar().showMessage(f"已保存报价快照「{label}」至数据库。")
            self.append_log(f"已创建报价快照「{label}」（备注：{notes or '无'}）。")
            QMessageBox.information(
                self,
                "报价快照已保存",
                f"报价快照「{label}」已写入本地数据库（{self.db.db_path.name}）。",
            )
        except Exception as exc:
            self.append_log(f"[快照保存失败] {exc}")
            QMessageBox.critical(self, "保存快照失败", f"保存报价快照失败：\n{exc}")

    def apply_historical_process_to_part(
        self,
        drawing_no: str,
        steps: List[ProcessStep],
        *,
        reviewer_note: str = "",
        include_note: bool = False,
        source_label: str = "",
    ) -> bool:
        """Clone historical steps onto drawing_no, clearing stale rates so they re-score at current project rates."""
        self.review_panel.flush_pending_edits()
        if self.result is None or not steps:
            return False
        part = next((p for p in self.result.parts if p.drawing_no == drawing_no), None)
        if part is None:
            return False

        cloned_steps: List[ProcessStep] = []
        for idx, raw_st in enumerate(steps, start=1):
            st = raw_st.model_copy(deep=True)
            st.step_no = idx * 10
            st.total_hours = 0.0
            st.cost_rmb = 0.0
            if st.step_type == "inhouse":
                st.custom_rate_rmb_h = None
                st.fixed_cost_rmb = None
                eq = self._rates.get_equipment(st.equipment_code) if st.equipment_code else None
                if eq is not None:
                    st.workcenter = eq.workcenter
                    st.equipment = eq.name
                else:
                    st.equipment_code = None
                    st.equipment = self._rates.get_workcenter(st.workcenter).equipment_label
            else:
                st.equipment_code = None
                st.setup_hours = 0.0
                st.run_hours_per_unit = 0.0
                st.custom_rate_rmb_h = None
                st.fixed_cost_rmb = None
            cloned_steps.append(st)

        ov = self._part_reviews.get(drawing_no)
        ov = ov.model_copy(deep=True) if ov is not None else PartReviewOverride()
        ov.custom_steps = cloned_steps
        ov.review_status = "已调整"
        if include_note and reviewer_note.strip():
            ov.reviewer_note = reviewer_note.strip()

        self._part_reviews[drawing_no] = ov
        self._reviews_dirty = True
        self._selected_drawing_no = drawing_no
        self.recalculate()
        self.select_part_by_drawing_no(drawing_no)
        src_hint = f"（来源：{source_label}）" if source_label else ""
        self.append_log(
            f"已套用历史工艺{src_hint}到零件 {drawing_no}（共 {len(cloned_steps)} 道工序，已按当前统一费率重算）。"
        )
        return True

    def _on_library_apply_history_steps(
        self,
        target_drawing_no: str,
        steps_obj: object,
        reviewer_note: str,
        include_note: bool,
        source_label: str,
    ) -> None:
        if not isinstance(steps_obj, list):
            return
        dno = str(target_drawing_no or "").strip()
        if not dno or self.result is None or not any(p.drawing_no == dno for p in self.result.parts):
            QMessageBox.information(self, "未选中目标零件", "请先在主窗口 Tab 1 中选择一个有效的目标零件。")
            return
        ok = self.apply_historical_process_to_part(
            dno,
            steps_obj,
            reviewer_note=reviewer_note,
            include_note=include_note,
            source_label=source_label,
        )
        if ok:
            self.statusBar().showMessage(
                f"已将历史工艺（{source_label}）套用到零件 {dno} 并按当前费率重算"
            )
            if self._project_library_dialog is not None:
                self._project_library_dialog.accept()

    def open_sidecar_folder(self, folder_path: Path) -> int:
        """Load parts from *.bp2sw.json sidecars (schema_version 1 or legacy) in folder_path."""
        folder = Path(folder_path)
        parts = load_parts_from_sidecar_dir(folder, recursive=True)
        if not parts:
            return 0
        self.load_external_parts(
            parts,
            project_name=folder.name,
            export_dir=folder,
            source_label="SW 伴生图纸目录 (.bp2sw.json)",
        )
        self.append_log(f"已导入 SW 伴生图纸目录：{folder}（共 {len(parts)} 种零件）")
        return len(parts)

    def _on_open_sidecar_folder(self) -> None:
        start_dir = str(self.drawing_root_dir or (self.bom_path.parent if self.bom_path else Path.home()))
        dir_str = QFileDialog.getExistingDirectory(
            self, "选择 SW 伴生图纸目录（含 .bp2sw.json）", start_dir
        )
        if not dir_str:
            return
        try:
            count = self.open_sidecar_folder(Path(dir_str))
            if count <= 0:
                QMessageBox.warning(
                    self,
                    "未发现伴生数据",
                    f"在所选目录中未发现可加载的 .bp2sw.json 伴生零件数据：\n{dir_str}",
                )
        except Exception as exc:
            self.append_log(f"[导入伴生图纸目录失败] {exc}")
            QMessageBox.critical(self, "导入伴生图纸目录失败", f"解析伴生图纸目录失败：\n{exc}")

    def open_drawing_folder(self, folder: Path) -> bool:
        """Discover and load a project (BOM + specs + blueprints + companion reviews) from a drawing folder."""
        folder_p = Path(folder)
        discovered = discover_project_in_folder(folder_p)
        if discovered is None:
            if not folder_p.is_dir():
                return False
            return self.open_sidecar_folder(folder_p) > 0
        bom_p, specs_p, bp_p = discovered
        self.load_project(bom_p, specs_p, bp_p)
        return True

    def _on_open_drawing_folder(self) -> None:
        start_dir = str(self.drawing_root_dir or (self.bom_path.parent if self.bom_path else Path.home()))
        dir_str = QFileDialog.getExistingDirectory(
            self, "选择图纸目录（自动载入 BOM 与 _工艺文档）", start_dir
        )
        if not dir_str:
            return
        try:
            loaded = self.open_drawing_folder(Path(dir_str))
            if not loaded:
                QMessageBox.warning(
                    self,
                    "未发现 BOM 文件",
                    f"在所选目录中未发现可加载的 BOM Excel 文件或 {COMPANION_DOCS_DIRNAME} 清单：\n{dir_str}",
                )
        except Exception as exc:
            self.append_log(f"[打开图纸目录失败] {exc}")
            QMessageBox.critical(self, "打开图纸目录失败", f"解析图纸目录失败：\n{exc}")

    # --- Equipment & Parts Database Lifecycle APIs ---
    def _set_active_database(self, db: ProcessDatabase) -> None:
        self.db = db
        default_db = (self.config_dir / "mfg_quote.db").resolve()
        try:
            is_default = db.db_path.resolve() == default_db
        except OSError:
            is_default = False
        self._ui_prefs.active_db_path = "" if is_default else str(db.db_path.resolve())
        self._persist_ui_prefs()
        self._refresh_status_pills()
        self._refresh_library_dialog_if_open()

    def create_and_switch_database(self, path: Path, *, save_current: bool = True) -> Path:
        """Create a brand-new SQLite equipment-and-parts DB, switch active DB, and optionally save current state."""
        new_db = ProcessDatabase.create_new_database(path)
        self._set_active_database(new_db)
        new_db.save_presets_snapshot(self._rates)
        if save_current and self.result is not None and self.project_key:
            self.last_project_id = new_db.save_project_state(
                self.result,
                self._part_reviews,
                project_key=self.project_key,
                drawing_root_dir=self.drawing_root_dir,
                bom_path=self.bom_path,
                specs_dir=self.specs_dir,
                blueprints_dir=self.blueprints_dir,
            )
        new_db.checkpoint()
        self._refresh_library_dialog_if_open()
        self.append_log(f"已新建并切换设备零件数据库：{new_db.db_path}")
        return new_db.db_path

    def open_database(self, path: Path, *, load_presets: bool = False) -> Path:
        """Transactionally validate, open, and switch to an existing SQLite equipment-and-parts database."""
        opened_db = ProcessDatabase.open_existing_database(path)
        snap = opened_db.load_presets_snapshot() if load_presets else None

        # Commit active database & UI preferences only after schema & preset validation succeed
        self._set_active_database(opened_db)
        if snap is not None:
            self._rates = snap
            self.rate_settings.load_rates(self._rates)
            self.review_panel.set_rates(self._rates)
            self._sync_rate_profile_combo(self._rates.preset_name)
            if self._raw_parts:
                self.recalculate()
        self._refresh_library_dialog_if_open()
        self.append_log(f"已打开设备零件数据库：{opened_db.db_path}")
        return opened_db.db_path

    def import_database_file(self, path: Path, *, merge: bool = True) -> Dict[str, int]:
        """Import/merge a .db/.sqlite or v2.5 .json database backup into the active database."""
        counts = self.db.import_database(path, merge=merge)
        self.db.checkpoint()
        self._refresh_library_dialog_if_open()
        self.append_log(
            f"已导入数据库 {path.name}：新增项目 {counts['projects_added']}，"
            f"更新项目 {counts['projects_updated']}，导入零件 {counts['parts_imported']}，"
            f"导入快照 {counts['snapshots_imported']}，导入参数库 {counts['presets_imported']}。"
        )
        return counts

    def export_database_file(self, path: Path) -> Path:
        """Flush active presets snapshot and atomically export the active database to .db/.sqlite or .json."""
        self.db.save_presets_snapshot(self._rates)
        if self.project_key:
            self._save_costing_schemes()
        self.db.checkpoint()
        out = self.db.export_database(path)
        self.append_log(f"已导出设备零件数据库备份：{out}")
        return out

    def _on_db_create_clicked(self) -> None:
        file_str, _ = QFileDialog.getSaveFileName(
            self,
            "新建设备零件数据库",
            str(self.db.db_path.parent / "workshop_parts.db"),
            "SQLite 数据库 (*.db *.sqlite)",
        )
        if not file_str:
            return
        try:
            target = Path(file_str)
            if target.suffix.lower() not in (".db", ".sqlite"):
                target = target.with_suffix(".db")
            saved = self.create_and_switch_database(target, save_current=True)
            self.statusBar().showMessage(f"已新建并切换到数据库：{saved.name}")
            QMessageBox.information(self, "新建数据库成功", f"已创建并切换到新的设备零件数据库：\n{saved}")
        except Exception as exc:
            self.append_log(f"[新建数据库失败] {exc}")
            QMessageBox.critical(self, "新建数据库失败", f"创建设备零件数据库失败：\n{exc}")

    def _on_db_open_clicked(self) -> None:
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            "打开/切换设备零件数据库",
            str(self.db.db_path.parent),
            "SQLite 数据库 (*.db *.sqlite)",
        )
        if not file_str:
            return
        try:
            target = Path(file_str)
            probe_db = ProcessDatabase.open_existing_database(target)
            has_presets = probe_db.load_presets_snapshot() is not None
            load_presets = False
            if has_presets:
                ans = QMessageBox.question(
                    self,
                    "同步加载库内设备参数？",
                    f"目标数据库「{target.name}」包含保存的设备机时与材料基础参数库。\n"
                    "是否在切换数据库的同时加载该库的设备与基础参数配置？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                load_presets = ans == QMessageBox.StandardButton.Yes
            opened = self.open_database(target, load_presets=load_presets)
            self.statusBar().showMessage(f"已切换数据库：{opened.name}")
        except Exception as exc:
            self.append_log(f"[打开数据库失败] {exc}")
            QMessageBox.critical(self, "打开数据库失败", f"打开设备零件数据库失败：\n{exc}")

    def _on_db_import_clicked(self) -> None:
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入合并设备零件数据库",
            str(self.db.db_path.parent),
            "数据库文件 (*.db *.sqlite *.json)",
        )
        if not file_str:
            return
        try:
            counts = self.import_database_file(Path(file_str), merge=True)
            QMessageBox.information(
                self,
                "导入合并成功",
                f"已将外部数据库合并到当前库（{self.db.db_path.name}）：\n\n"
                f"- 新增项目：{counts['projects_added']} 个\n"
                f"- 更新项目：{counts['projects_updated']} 个\n"
                f"- 导入零件工艺记录：{counts['parts_imported']} 条\n"
                f"- 导入报价快照：{counts['snapshots_imported']} 条\n"
                f"- 更新基础参数快照：{counts['presets_imported']} 项",
            )
        except Exception as exc:
            self.append_log(f"[导入数据库失败] {exc}")
            QMessageBox.critical(self, "导入数据库失败", f"导入数据库文件失败：\n{exc}")

    def _on_db_export_clicked(self) -> None:
        default_name = f"{self.db.db_path.stem}_backup_{datetime.date.today().isoformat()}.db"
        file_str, selected_filter = QFileDialog.getSaveFileName(
            self,
            "导出/备份设备零件数据库",
            str(self.db.db_path.parent / default_name),
            "SQLite 数据库备份 (*.db *.sqlite);;JSON 结构化备份 (*.json)",
        )
        if not file_str:
            return
        try:
            target = Path(file_str)
            if not target.suffix:
                target = target.with_suffix(".json" if "json" in selected_filter.lower() else ".db")
            out = self.export_database_file(target)
            QMessageBox.information(self, "导出备份成功", f"设备零件数据库已一致导出至：\n{out}")
        except Exception as exc:
            self.append_log(f"[导出数据库失败] {exc}")
            QMessageBox.critical(self, "导出数据库失败", f"导出数据库失败：\n{exc}")

    def _on_db_save_clicked(self) -> None:
        try:
            self.save_all_reviews_and_rates()
            self.statusBar().showMessage(f"已保存当前数据库并完成 WAL 落盘：{self.db.db_path.name}")
            QMessageBox.information(
                self,
                "数据库保存成功",
                f"当前项目、设备基础参数库已保存并刷盘至：\n{self.db.db_path}",
            )
        except Exception as exc:
            self.append_log(f"[保存数据库失败] {exc}")
            QMessageBox.critical(self, "保存数据库失败", f"保存当前数据库失败：\n{exc}")

    def _on_load_z25_clicked(self) -> None:
        try:
            self.load_z25_project()
        except Exception as exc:
            self.append_log(f"[载入失败] {exc}")
            QMessageBox.critical(self, "载入失败", f"载入 Z25-20 项目失败:\n{exc}")

    def _on_open_custom_bom(self) -> None:
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            "选择 BOM Excel 文件",
            str(self.bom_path.parent if self.bom_path else Path.home()),
            "Excel 文件 (*.xlsx)",
        )
        if not file_str:
            return
        try:
            self.load_project(Path(file_str), self.specs_dir, self.blueprints_dir)
        except Exception as exc:
            self.append_log(f"[打开 BOM 失败] {exc}")
            QMessageBox.critical(self, "打开 BOM 失败", f"解析 BOM 文件失败:\n{exc}")

    def _on_select_specs_dir(self) -> None:
        dir_str = QFileDialog.getExistingDirectory(
            self, "选择图纸解析 JSON 规格目录", str(self.specs_dir or Path.home())
        )
        if not dir_str:
            return
        if self.bom_path is None:
            self.specs_dir = Path(dir_str)
            self.statusBar().showMessage(f"已设定规格目录：{dir_str}")
            self.append_log(f"已设定图纸规格目录：{dir_str}")
            return
        try:
            self.load_project(self.bom_path, Path(dir_str), self.blueprints_dir)
        except Exception as exc:
            self.append_log(f"[合并规格失败] {exc}")
            QMessageBox.critical(self, "合并规格失败", f"合并图纸 JSON 规格目录失败:\n{exc}")

    def _on_save_all_reviews_clicked(self) -> None:
        try:
            rev_path, rates_path = self.save_all_reviews_and_rates()
            cdir = rates_path.parent
            docs_line = (
                f"\n- 图纸伴生工艺文档：{self.last_companion_docs_dir}"
                if self.last_companion_docs_dir is not None
                else ""
            )
            self.statusBar().showMessage(
                f"已保存至数据库 ({self.db.db_path.name}) 及基础参数预置库"
            )
            QMessageBox.information(
                self,
                "保存成功",
                f"报价方案、人工复审、基础参数预置库与本地数据库已保存：\n"
                f"- 主数据库：{self.db.db_path}\n"
                f"- 配置目录：{cdir}（{rev_path.name} / {rates_path.name} 及 4 套独立预置库）"
                f"{docs_line}",
            )
        except Exception as exc:
            self.append_log(f"[保存失败] {exc}")
            QMessageBox.critical(self, "保存失败", f"保存复审与基础参数配置失败:\n{exc}")

    def _on_import_reviewed_excel_clicked(self) -> None:
        if self._require_result() is None:
            return
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            "选择已复审的工艺与成本总表 Excel",
            str(self.export_dir if self.export_dir.exists() else Path.home()),
            "Excel 文件 (*.xlsx)",
        )
        if not file_str:
            return
        try:
            cnt = self.import_reviewed_excel(Path(file_str))
            assert self.result is not None
            self.statusBar().showMessage(f"已导入 {cnt} 项复审调参并实时汇总总成本")
            QMessageBox.information(
                self,
                "导入成功并已重算总成本",
                f"已从 Excel 导入 {cnt} 个零件的复审状态与调参（并同步更新设备机时价格库），\n"
                f"配置已保存到 part_reviews.json / shop_rates.json / equipment_catalog.json。\n\n"
                f"自制件核算总成本：¥{self.result.self_made_cost:,.2f}\n"
                f"最终总报价：¥{self.result.grand_total_quote:,.2f}",
            )
        except Exception as exc:
            self.append_log(f"[导入失败] {exc}")
            QMessageBox.critical(self, "导入失败", f"导入已复审 Excel 失败:\n{exc}")

    def _require_result(self) -> Optional[ProjectAnalysisResult]:
        if self.result is None:
            QMessageBox.warning(self, "尚未载入项目", "请先载入 Z25-20 项目或打开自定义 BOM。")
            return None
        return self.result

    def _on_export_master_excel(self) -> None:
        res = self._require_result()
        if res is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "导出 8 工作表总表 Excel",
            str(self.export_dir / "Z25-20_工艺成本与排程总表.xlsx"),
            "Excel 文件 (*.xlsx)",
        )
        if not out_str:
            return
        try:
            from mfg_quote.exporters import export_master_workbook

            saved = export_master_workbook(res, Path(out_str))
            self.export_dir = saved.parent
            self._refresh_status_pills()
            self.append_log(f"已导出 8 工作表总表 Excel：{saved}")
            QMessageBox.information(self, "导出成功", f"工艺、成本与排程总表已导出至:\n{saved}")
        except Exception as exc:
            self.append_log(f"[导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出 Excel 总表失败:\n{exc}")

    def _on_export_process_cards(self) -> None:
        res = self._require_result()
        if res is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        dir_str = QFileDialog.getExistingDirectory(self, "选择工艺过程卡导出目录", str(self.export_dir))
        if not dir_str:
            return
        try:
            from mfg_quote.exporters import export_process_cards

            md_files, html_book = export_process_cards(res, Path(dir_str))
            self.export_dir = Path(dir_str)
            self._refresh_status_pills()
            self.append_log(f"已导出 {len(md_files)} 份工艺过程卡：{html_book}")
            QMessageBox.information(
                self,
                "导出成功",
                f"已生成 {len(md_files)} 份 Markdown 工艺过程卡及汇总打印页:\n{html_book}",
            )
        except Exception as exc:
            self.append_log(f"[导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出工艺过程卡失败:\n{exc}")

    # ------------------------------------------------------------------
    # Single & Batch Per-Part Export / Import / Printable A4 Cards
    # ------------------------------------------------------------------
    def _find_part_by_dno(self, drawing_no: str) -> Optional[PartItem]:
        if self.result is None:
            return None
        return next((p for p in self.result.parts if p.drawing_no == drawing_no), None)

    def _on_export_single_part(self, drawing_no: str) -> None:
        res = self._require_result()
        if res is None:
            return
        part = self._find_part_by_dno(drawing_no)
        if part is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        safe_dno = drawing_no.replace("/", "-").replace("\\", "-")
        default_name = f"{safe_dno}_{part.name}_工艺明细.xlsx"
        out_str, sel_filter = QFileDialog.getSaveFileName(
            self,
            "导出本件工艺明细",
            str(self.export_dir / default_name),
            "Excel 工艺明细 (*.xlsx);;JSON 工艺明细 (*.json)",
        )
        if not out_str:
            return
        out_p = Path(out_str)
        if not out_p.suffix:
            out_p = out_p.with_suffix(".json" if "json" in sel_filter.lower() else ".xlsx")
        try:
            from mfg_quote.exporters import (
                export_per_part_process_excel,
                export_per_part_process_json,
            )

            if out_p.suffix.lower() == ".json":
                saved = export_per_part_process_json(part, res.rates, res.rates.batch_sets, out_p)
            else:
                saved = export_per_part_process_excel(part, res.rates, res.rates.batch_sets, out_p)
            self.export_dir = saved.parent
            self._refresh_status_pills()
            self.append_log(f"已导出单件工艺明细 ({drawing_no})：{saved}")
            QMessageBox.information(self, "导出成功", f"已导出 {drawing_no} 工艺明细：\n{saved}")
        except Exception as exc:
            self.append_log(f"[单件导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出单件工艺明细失败：\n{exc}")

    def _on_import_single_part(self, drawing_no: str) -> None:
        res = self._require_result()
        if res is None:
            return
        file_str, _ = QFileDialog.getOpenFileName(
            self,
            "导入本件工艺明细",
            str(self.export_dir if self.export_dir.exists() else Path.home()),
            "工艺明细文件 (*.xlsx *.json)",
        )
        if not file_str:
            return
        try:
            from mfg_quote.exporters import (
                import_per_part_process_file,
                parsed_record_to_override,
            )

            parsed = import_per_part_process_file(file_str)
            target_part = self._find_part_by_dno(drawing_no) or self._find_part_by_dno(parsed["drawing_no"])
            if target_part is None:
                raise ValueError(f"未找到匹配的零件图号：{drawing_no}")
            ov = parsed_record_to_override(parsed, self._rates, base_part=target_part)
            step_cnt = len(ov.custom_steps or [])
            self._part_reviews[target_part.drawing_no] = ov
            self._reviews_dirty = True
            self._selected_drawing_no = target_part.drawing_no
            self.recalculate()
            self.append_log(f"已导入单件工艺明细 ({target_part.drawing_no})，共 {step_cnt} 道工序。")
            QMessageBox.information(
                self,
                "导入成功",
                f"已更新零件 {target_part.drawing_no}（{step_cnt} 道工序）并重新核算成本。",
            )
        except Exception as exc:
            self.append_log(f"[单件导入失败] {exc}")
            QMessageBox.critical(self, "导入失败", f"导入单件工艺明细失败：\n{exc}")

    def _on_print_single_part_card(self, drawing_no: str) -> None:
        res = self._require_result()
        if res is None:
            return
        part = self._find_part_by_dno(drawing_no)
        if part is None:
            return
        include_costs = not self._process_only_mode
        if not self._process_only_mode:
            ans = QMessageBox.question(
                self,
                "选择打印版本",
                "是否包含金额与单价信息？\n点击「是」导出含金额版；点击「否」导出车间无金额打印版。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            include_costs = ans == QMessageBox.StandardButton.Yes
        self.export_dir.mkdir(parents=True, exist_ok=True)
        safe_dno = drawing_no.replace("/", "-").replace("\\", "-")
        default_name = f"{safe_dno}_{part.name}_工艺卡.pdf"
        out_str, sel_filter = QFileDialog.getSaveFileName(
            self,
            "导出单件供打印 A4 工艺过程卡",
            str(self.export_dir / default_name),
            "PDF 矢量工艺卡 (*.pdf);;HTML 可打印工艺卡 (*.html)",
        )
        if not out_str:
            return
        out_p = Path(out_str)
        if not out_p.suffix:
            out_p = out_p.with_suffix(".html" if "html" in sel_filter.lower() else ".pdf")
        try:
            from mfg_quote.exporters import (
                export_printable_process_cards_html,
                export_printable_process_cards_pdf,
            )

            if out_p.suffix.lower() == ".html":
                saved = export_printable_process_cards_html(
                    res, out_p, selected_drawing_nos=[drawing_no], include_costs=include_costs
                )
            else:
                saved = export_printable_process_cards_pdf(
                    res, out_p, selected_drawing_nos=[drawing_no], include_costs=include_costs
                )
            self.export_dir = saved.parent
            self._refresh_status_pills()
            self.append_log(f"已导出单件供打印工艺卡 ({drawing_no})：{saved}")
            QMessageBox.information(self, "导出成功", f"供打印工艺过程卡已保存至：\n{saved}")
        except Exception as exc:
            self.append_log(f"[工艺卡导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出单件工艺过程卡失败：\n{exc}")

    def batch_export_process_details(
        self,
        target_path: Path,
        *,
        as_zip: bool = False,
        selected_drawing_nos: Optional[List[str]] = None,
        include_costs: Optional[bool] = None,
    ) -> Dict[str, object]:
        """Headless-friendly batch export wrapper operating on checked or filtered parts."""
        if self.result is None:
            raise RuntimeError("项目尚未载入，无法批量导出。")
        chosen = selected_drawing_nos if selected_drawing_nos is not None else self.selected_or_filtered_drawing_nos()
        inc_cost = (not self._process_only_mode) if include_costs is None else bool(include_costs)
        from mfg_quote.exporters import export_batch_part_process_details

        return export_batch_part_process_details(
            self.result,
            target_path,
            selected_drawing_nos=chosen,
            as_zip=as_zip,
            include_printable_pdf=True,
            include_printable_html=True,
            include_master_xlsx=True,
            include_costs=inc_cost,
        )

    def batch_import_process_details_from(self, source: Path) -> Dict[str, object]:
        """Headless-friendly batch import wrapper updating reviews and recalculating."""
        if self.result is None:
            raise RuntimeError("项目尚未载入，无法批量导入。")
        from mfg_quote.exporters import import_batch_process_details

        ov_map, stats = import_batch_process_details(source, self.result.parts, self._rates)
        if ov_map:
            self._part_reviews.update(ov_map)
            self._reviews_dirty = True
            self.recalculate()
        return stats

    def _on_batch_export_folder_clicked(self) -> None:
        res = self._require_result()
        if res is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        dir_str = QFileDialog.getExistingDirectory(self, "选择批量导出目标文件夹", str(self.export_dir))
        if not dir_str:
            return
        try:
            summary = self.batch_export_process_details(Path(dir_str), as_zip=False)
            self.append_log(
                f"已批量导出 {summary['part_count']} 项零件工艺明细（共 {summary['file_count']} 个文件）至：{dir_str}"
            )
            QMessageBox.information(
                self,
                "批量导出完成",
                f"已导出 {summary['part_count']} 项零件（共 {summary['file_count']} 个文件）：\n{dir_str}",
            )
        except Exception as exc:
            self.append_log(f"[批量导出失败] {exc}")
            QMessageBox.critical(self, "批量导出失败", f"批量导出失败：\n{exc}")

    def _on_batch_export_zip_clicked(self) -> None:
        res = self._require_result()
        if res is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        default_zip = f"{self.project_name or 'project'}_工艺明细打包.zip"
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "批量下载工艺明细 (.ZIP)",
            str(self.export_dir / default_zip),
            "ZIP 压缩包 (*.zip)",
        )
        if not out_str:
            return
        try:
            summary = self.batch_export_process_details(Path(out_str), as_zip=True)
            self.append_log(
                f"已批量打包下载 {summary['part_count']} 项零件（共 {summary['file_count']} 个文件）：{summary['target_path']}"
            )
            QMessageBox.information(
                self,
                "批量打包完成",
                f"已打包 {summary['part_count']} 项零件（共 {summary['file_count']} 个文件）：\n{summary['target_path']}",
            )
        except Exception as exc:
            self.append_log(f"[批量打包失败] {exc}")
            QMessageBox.critical(self, "批量打包失败", f"批量打包失败：\n{exc}")

    def _on_export_printable_cards_clicked(self) -> None:
        res = self._require_result()
        if res is None:
            return
        include_costs = not self._process_only_mode
        if not self._process_only_mode:
            ans = QMessageBox.question(
                self,
                "选择打印版本",
                "导出的供打印工艺过程卡是否包含金额与单价？\n点击「是」导出含金额版；点击「否」导出车间无金额打印版。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            include_costs = ans == QMessageBox.StandardButton.Yes
        chosen = self.selected_or_filtered_drawing_nos()
        self.export_dir.mkdir(parents=True, exist_ok=True)
        out_str, sel_filter = QFileDialog.getSaveFileName(
            self,
            "导出供打印工艺过程卡",
            str(self.export_dir / "供打印工艺过程卡合集.pdf"),
            "PDF 矢量工艺卡 (*.pdf);;HTML 可打印工艺卡 (*.html)",
        )
        if not out_str:
            return
        out_p = Path(out_str)
        if not out_p.suffix:
            out_p = out_p.with_suffix(".html" if "html" in sel_filter.lower() else ".pdf")
        try:
            from mfg_quote.exporters import (
                export_printable_process_cards_html,
                export_printable_process_cards_pdf,
            )

            if out_p.suffix.lower() == ".html":
                saved = export_printable_process_cards_html(
                    res, out_p, selected_drawing_nos=chosen, include_costs=include_costs
                )
            else:
                saved = export_printable_process_cards_pdf(
                    res, out_p, selected_drawing_nos=chosen, include_costs=include_costs
                )
            self.append_log(f"已导出供打印工艺过程卡（{len(chosen)} 项）：{saved}")
            QMessageBox.information(
                self,
                "导出成功",
                f"已生成 {len(chosen)} 项零件的供打印 A4 工艺过程卡：\n{saved}",
            )
        except Exception as exc:
            self.append_log(f"[工艺卡导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出供打印工艺过程卡失败：\n{exc}")

    def _on_batch_import_clicked(self) -> None:
        res = self._require_result()
        if res is None:
            return
        choice, ok = QInputDialog.getItem(
            self,
            "选择批量导入方式",
            "请选择导入来源类型：",
            ["选择 ZIP 压缩包 (.zip)", "选择文件夹"],
            0,
            False,
        )
        if not ok:
            return
        if "ZIP" in choice:
            src_str, _ = QFileDialog.getOpenFileName(
                self,
                "选择批量工艺明细 ZIP 压缩包",
                str(self.export_dir if self.export_dir.exists() else Path.home()),
                "ZIP 压缩包 (*.zip)",
            )
        else:
            src_str = QFileDialog.getExistingDirectory(
                self,
                "选择包含单件工艺明细的文件夹",
                str(self.export_dir if self.export_dir.exists() else Path.home()),
            )
        if not src_str:
            return
        try:
            stats = self.batch_import_process_details_from(Path(src_str))
            msg = (
                f"匹配并更新零件：{stats['matched_count']} 项\n"
                f"未匹配文件：{len(stats['unmatched_files'])} 个\n"
                f"解析失败：{len(stats['errors'])} 个"
            )
            self.append_log(f"批量导入完成：匹配 {stats['matched_count']} 项，未匹配 {len(stats['unmatched_files'])} 个，错误 {len(stats['errors'])} 个。")
            QMessageBox.information(self, "批量导入完成", msg)
        except Exception as exc:
            self.append_log(f"[批量导入失败] {exc}")
            QMessageBox.critical(self, "批量导入失败", f"批量导入失败：\n{exc}")

    def _on_export_customer_quote(self) -> None:
        res = self._require_result()
        if res is None:
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        dir_str = QFileDialog.getExistingDirectory(self, "选择客户报价单导出目录", str(self.export_dir))
        if not dir_str:
            return
        try:
            from mfg_quote.exporters import export_customer_quote

            out_dir = Path(dir_str)
            q_html, q_xlsx = export_customer_quote(
                res,
                out_dir / "Z25-20_客户报价单.html",
                out_dir / "Z25-20_客户报价单.xlsx",
            )
            self.export_dir = out_dir
            self._refresh_status_pills()
            self.append_log(f"已导出客户报价单：{q_xlsx}")
            QMessageBox.information(
                self,
                "导出成功",
                f"客户报价单已导出至:\nHTML: {q_html}\nExcel: {q_xlsx}",
            )
        except Exception as exc:
            self.append_log(f"[导出失败] {exc}")
            QMessageBox.critical(self, "导出失败", f"导出客户报价单失败:\n{exc}")

    def export_all_to_dir(self, out_dir: Path) -> Dict[str, object]:
        """Synchronous export helper returning output file paths (for tests & scripting)."""
        res = self.result
        if res is None:
            raise RuntimeError("项目尚未载入，无法导出。")
        out_dir.mkdir(parents=True, exist_ok=True)
        from mfg_quote.exporters import (
            export_customer_quote,
            export_master_workbook,
            export_process_cards,
        )

        master_xlsx = export_master_workbook(res, out_dir / "Z25-20_工艺成本与排程总表.xlsx")
        md_files, process_html = export_process_cards(res, out_dir)
        quote_html, quote_xlsx = export_customer_quote(
            res,
            out_dir / "Z25-20_客户报价单.html",
            out_dir / "Z25-20_客户报价单.xlsx",
        )
        self.append_log(f"已同步导出全套文件至：{out_dir}")
        return {
            "out_dir": str(out_dir),
            "master_xlsx": str(master_xlsx),
            "md_count": len(md_files),
            "process_html": str(process_html),
            "quote_html": str(quote_html),
            "quote_xlsx": str(quote_xlsx),
        }

    def _on_export_all_clicked(self) -> None:
        res = self._require_result()
        if res is None:
            return
        if self._export_worker is not None and self._export_worker.isRunning():
            return
        self.export_dir.mkdir(parents=True, exist_ok=True)
        dir_str = QFileDialog.getExistingDirectory(self, "选择一键全部导出目标目录", str(self.export_dir))
        if not dir_str:
            return
        out_dir = Path(dir_str)
        self.export_dir = out_dir
        self._refresh_status_pills()

        self.act_exp_all.setEnabled(False)
        self.btn_export_menu.setEnabled(False)
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(5)
        self.append_log(f"开始一键全部导出至：{out_dir}")

        worker = ExportWorker(res, out_dir)
        worker.progress.connect(self._on_export_progress)
        worker.finished_ok.connect(self._on_export_finished)
        worker.failed.connect(self._on_export_failed)
        self._export_worker = worker
        worker.start()

    def _on_export_progress(self, pct: int, msg: str) -> None:
        self.progress_bar.setValue(pct)
        self.statusBar().showMessage(msg)

    def _on_export_finished(self, outputs: Dict[str, object]) -> None:
        self.act_exp_all.setEnabled(True)
        self.btn_export_menu.setEnabled(True)
        self.progress_bar.setVisible(False)
        self.statusBar().showMessage(f"一键全部导出完成：{outputs['out_dir']}")
        self.append_log(f"一键全部导出完成：{outputs['out_dir']}")
        QMessageBox.information(
            self,
            "一键全部导出完成",
            f"全部工艺、成本与报价文件已成功生成：\n\n"
            f"1. 8工作表总表：{outputs['master_xlsx']}\n"
            f"2. 工艺过程卡：{outputs['md_count']} 份 Markdown + 汇总 HTML\n"
            f"   {outputs['process_html']}\n"
            f"3. 客户报价单(HTML)：{outputs['quote_html']}\n"
            f"4. 客户报价单(Excel)：{outputs['quote_xlsx']}",
        )

    def _on_export_failed(self, err_msg: str) -> None:
        self.act_exp_all.setEnabled(True)
        self.btn_export_menu.setEnabled(True)
        self.progress_bar.setVisible(False)
        self.statusBar().showMessage("导出失败")
        self.append_log(f"[导出失败] {err_msg}")
        QMessageBox.critical(self, "一键导出失败", f"后台导出过程发生错误:\n{err_msg}")

    def shutdown_workers(self) -> None:
        """Idempotently flush edits, persist reviews quietly, checkpoint DB, and stop background workers."""
        if self._shutdown_done:
            return
        self._shutdown_done = True

        if hasattr(self, "_auto_update_timer") and shiboken6.isValid(self._auto_update_timer):
            self._auto_update_timer.stop()

        if hasattr(self, "_recalc_feedback_timer") and shiboken6.isValid(self._recalc_feedback_timer):
            self._recalc_feedback_timer.stop()

        if hasattr(self, "review_panel") and shiboken6.isValid(self.review_panel):
            try:
                self.review_panel.flush_pending_edits()
            except RuntimeError as exc:
                logger.warning("Failed flushing review panel edits on shutdown: %s", exc)

        has_non_empty_reviews = any(
            not ov.is_empty_default() for ov in self._part_reviews.values()
        )
        if self._reviews_dirty or has_non_empty_reviews:
            self._persist_current_reviews_quietly(flush_panel=False)

        if getattr(self, "db", None) is not None:
            try:
                self.db.checkpoint()
            except (sqlite3.Error, OSError) as exc:
                logger.warning("SQLite WAL checkpoint failed on shutdown: %s", exc)
            close_fn = getattr(self.db, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except (sqlite3.Error, OSError) as exc:
                    logger.warning("SQLite close failed on shutdown: %s", exc)

        if self._project_library_dialog is not None:
            if shiboken6.isValid(self._project_library_dialog):
                self._project_library_dialog.close()
                self._project_library_dialog.deleteLater()
            self._project_library_dialog = None

        if self._export_worker is not None:
            if shiboken6.isValid(self._export_worker) and self._export_worker.isRunning():
                self._export_worker.wait(5000)
            self._export_worker = None

        if self._update_check_worker is not None:
            upd_worker = self._update_check_worker
            self._update_check_worker = None
            if shiboken6.isValid(upd_worker):
                retire_update_worker(
                    upd_worker,
                    wait_ms=3000,
                    disconnect_signals=(
                        upd_worker.finished_result,
                        upd_worker.failed,
                    ),
                )

    def closeEvent(self, event) -> None:
        self.shutdown_workers()
        super().closeEvent(event)
        if not self._embedded:
            self.deleteLater()
