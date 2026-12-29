"""Main PySide6 desktop GUI window for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import dataclasses
import datetime
import html
import inspect
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import shiboken6
from PySide6.QtCore import QSize, Qt, QThread, QThreadPool, QTimer
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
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

from ..antigravity_agent import (
    AntigravityBridgeManager,
    AntigravityCLIAgent,
    is_quota_exhausted_error,
)
from ..cad_ingest import ALL_SUPPORTED_EXTS, RASTER_EXTS, ingest_source_file
from ..config import AI_ENGINES, SW_LAUNCH_POLICIES, AppConfig, atomic_write_text
from ..excel_tracker import (
    export_progress_excel,
    guess_drawing_no_from_filename,
    load_bom_excel,
    normalize_drawing_no,
)
from ..folder_scanner import is_ignored_dir_name, is_ignored_file_name, scan_folders
from ..physics_validator import ValidationResult, validate_blueprint_spec
from ..presets import get_demo_presets
from ..schemas import BlueprintSpec, QAReport, TaskRecord
from ..sw_engine import BuildOutput
from ..updater import UpdateInfo
from ..version import APP_NAME, APP_VERSION
from ..workers import (
    GeminiAnalyzeRunnable,
    GeminiQARunnable,
    ImportIngestWorker,
    SolidWorksQueueWorker,
)
from .folder_import_dialog import MultiFolderImportDialog
from .icons import make_icon
from .image_viewer import ImageViewerWidget
from .settings_dialog import SettingsDialog
from .styles import THEME_ORDER, THEMES, ThemePalette, get_theme_palette, get_theme_qss
from .update_dialog import UpdateCheckThread, UpdateDialog


IMG_EXTS = ALL_SUPPORTED_EXTS

ENGINE_SHORT_LABELS: Dict[str, str] = {
    "antigravity_cli": "Antigravity CLI",
    "antigravity_bridge": "Antigravity 桥接",
    "gemini_api": "Gemini API",
}

ACTIVE_STATUS_TOKENS: Tuple[str, ...] = (
    "排队",
    "识图中",
    "生成脚本",
    "等待AGY",
    "建模中",
    "质检中",
    "执行",
)


def _classify_analyzed_spec(
    spec: BlueprintSpec,
    val: Optional[ValidationResult] = None,
) -> Tuple[str, str, ValidationResult]:
    """Classify a BlueprintSpec into (status, notes, validation_result)."""
    validation = validate_blueprint_spec(spec) if val is None else val
    all_warns = list(spec.warnings) + list(validation.warnings)
    status = "完成" if not all_warns else "完成(待复核)"
    notes = "；".join(all_warns) if all_warns else f"识别成功({spec.category})"
    return status, notes, validation


def _has_recoverable_completed_spec(task: TaskRecord) -> bool:
    """Return True when task holds a valid non-unreadable spec (and custom script when required)."""
    spec = task.get_spec()
    if spec is None:
        return False
    if (spec.drawing_number or "").strip().upper().startswith("UNREADABLE"):
        return False
    if spec.category == "custom_script" and not (task.custom_script or "").strip():
        return False
    return True


def is_task_analyzed_complete(task: TaskRecord) -> bool:
    """Return True when a task already has a complete, usable blueprint recognition result."""
    if not _has_recoverable_completed_spec(task):
        return False
    return "完成" in task.analyze_status or "已核对" in task.analyze_status


def has_completed_sw_artifacts(task: TaskRecord) -> bool:
    """Return True when at least one exported SolidWorks/drawing artifact exists on disk."""
    return any(
        bool(p) and os.path.exists(p)
        for p in (task.part_path, task.step_path, task.drawing_path, task.pdf_path, task.dwg_path)
    )


def is_task_sw_complete(task: TaskRecord) -> bool:
    """Return True when a task finished SolidWorks modeling and still has artifacts on disk."""
    return task.sw_status == "完成" and has_completed_sw_artifacts(task)


def _restore_prior_complete_status_if_valid(
    task: TaskRecord,
    update_notes: bool = False,
) -> bool:
    """Restore completed analyze_status (and optionally notes) if task holds a valid spec."""
    spec = task.get_spec()
    if spec is None:
        return False
    if (spec.drawing_number or "").strip().upper().startswith("UNREADABLE"):
        return False
    if spec.category == "custom_script" and not (task.custom_script or "").strip():
        return False
    status, notes, _val = _classify_analyzed_spec(spec)
    task.analyze_status = status
    if update_notes:
        task.notes = notes
    return True


def _normalize_loaded_task_statuses(task: TaskRecord) -> bool:
    """Reset stale transient statuses left over from a previous crash or restart."""
    changed = False
    if any(tok in task.analyze_status for tok in ACTIVE_STATUS_TOKENS):
        if not _restore_prior_complete_status_if_valid(task):
            task.analyze_status = "待识图"
        changed = True
    elif "失败" in task.analyze_status and is_quota_exhausted_error(task.notes):
        if _restore_prior_complete_status_if_valid(task, update_notes=True):
            changed = True
    if any(tok in task.sw_status for tok in ACTIVE_STATUS_TOKENS):
        task.sw_status = "完成" if has_completed_sw_artifacts(task) else "待建模"
        changed = True
    if any(tok in task.qa_status for tok in ACTIVE_STATUS_TOKENS):
        task.qa_status = "未质检"
        changed = True
    return changed


def _task_source_key(task: TaskRecord) -> str:
    src = task.source_path or task.image_path
    if src:
        return os.path.normcase(os.path.abspath(src))
    return f"__no_path__:{task.task_id}"


def filter_dropped_paths(paths: List[str]) -> Tuple[List[str], List[str], List[str]]:
    """Classify dropped local paths into (cad_or_image_files, bom_xlsx_files, directories)."""
    media_files: List[str] = []
    bom_files: List[str] = []
    directories: List[str] = []
    for raw in paths:
        if not raw:
            continue
        p = os.path.abspath(raw)
        if not os.path.exists(p):
            continue
        if os.path.isdir(p):
            if not is_ignored_dir_name(os.path.basename(p)):
                directories.append(p)
            continue
        name = os.path.basename(p)
        if is_ignored_file_name(name):
            continue
        ext = Path(p).suffix.lower()
        if ext == ".xlsx":
            bom_files.append(p)
        elif ext in ALL_SUPPORTED_EXTS:
            media_files.append(p)
    return media_files, bom_files, directories


_RETIRING_QTHREADS: List[QThread] = []


def _retire_qthread(thread: QThread) -> None:
    """Detach and keep a timed-out QThread alive until it exits cleanly."""
    for sig_name in (
        "progress",
        "item_ready",
        "item_failed",
        "batch_finished",
        "result_ready",
        "sw_connection_changed",
        "task_started",
        "task_log",
        "task_finished",
        "task_failed",
    ):
        sig = getattr(thread, sig_name, None)
        if sig is not None:
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
    try:
        thread.setParent(None)
    except (RuntimeError, TypeError):
        pass
    _RETIRING_QTHREADS[:] = [t for t in _RETIRING_QTHREADS if t.isRunning()]
    _RETIRING_QTHREADS.append(thread)

    def _prune(_t: QThread = thread) -> None:
        if _t in _RETIRING_QTHREADS:
            _RETIRING_QTHREADS.remove(_t)
        try:
            _t.deleteLater()
        except RuntimeError:
            pass

    thread.finished.connect(_prune)
    if thread.isFinished():
        _prune()


def _retire_import_worker(worker: ImportIngestWorker) -> None:
    """Backward-compatible wrapper retiring an ImportIngestWorker QThread."""
    _retire_qthread(worker)


class AntigravityBridgeDialog(QDialog):
    """Shows the auto-copied 1-line Antigravity command and live watcher hint."""

    def __init__(
        self,
        title: str,
        batch_path: Path,
        prompt_text: str,
        count: int,
        cfg: AppConfig,
        parent=None,
        palette: Optional[ThemePalette] = None,
    ):
        super().__init__(parent)
        self.cfg = cfg
        self.prompt_text = prompt_text
        self.batch_path = batch_path
        pal = palette or get_theme_palette(cfg.theme)
        self.setWindowTitle(title)
        self.resize(680, 340)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        banner = QLabel(
            f"<b>已导出 {count} 张蓝图到 Antigravity 并发桥接队列，并将下方指令自动复制到剪贴板。</b><br>"
            "请直接切到 <b>Antigravity 聊天窗口</b> 按 <b>Ctrl+V</b> 回车（复用你的 Antigravity 订阅额度）。<br>"
            "本桌面窗口已在后台每 1.5 秒实时监听结果目录，每完成一张即自动热更新。"
        )
        banner.setWordWrap(True)
        banner.setObjectName("infoBanner")
        v.addWidget(banner)

        self.txt_prompt = QPlainTextEdit(prompt_text)
        self.txt_prompt.setReadOnly(True)
        self.txt_prompt.setObjectName("codeEditor")
        v.addWidget(self.txt_prompt, stretch=1)

        self.chk_auto_sw = QCheckBox("每张图纸识图回传后，自动排入 SolidWorks 建模与出图（边识图边自动建模）")
        self.chk_auto_sw.setChecked(cfg.auto_build_sw_after_analyze)
        self.chk_auto_sw.toggled.connect(self._toggle_auto_sw)
        v.addWidget(self.chk_auto_sw)

        row = QHBoxLayout()
        btn_copy = QPushButton("重新复制指令")
        btn_copy.setObjectName("primaryBtn")
        btn_copy.setIconSize(QSize(14, 14))
        btn_copy.setIcon(make_icon("copy", "#ffffff", disabled_color=pal.text_disabled, size=14))
        btn_copy.clicked.connect(self._copy_prompt)
        btn_open_dir = QPushButton("打开桥接目录")
        btn_open_dir.setIconSize(QSize(14, 14))
        btn_open_dir.setIcon(make_icon("folder", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        btn_open_dir.clicked.connect(self._open_bridge_dir)
        btn_ok = QPushButton("知道了（后台持续监听）")
        btn_ok.setObjectName("successBtn")
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_copy)
        row.addWidget(btn_open_dir)
        row.addStretch()
        row.addWidget(btn_ok)
        v.addLayout(row)

    def _open_bridge_dir(self):
        target = str(self.batch_path.parent)
        try:
            os.startfile(target)
        except OSError as e:
            QMessageBox.warning(self, "无法打开目录", f"无法打开桥接目录：\n{target}\n\n{e}")

    def _toggle_auto_sw(self, checked: bool):
        self.cfg.auto_build_sw_after_analyze = checked
        self.cfg.save()

    def _copy_prompt(self):
        QApplication.clipboard().setText(self.prompt_text)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = AppConfig.load()
        self.tasks: List[TaskRecord] = []
        self.task_map: Dict[str, TaskRecord] = {}
        self.bom_data: Dict[str, Dict] = {}
        self.current_task_id: Optional[str] = None
        self._active_runnables = []
        self._batch_cancel_events: List[threading.Event] = []
        self._pending_reanalyze_snapshots: Dict[str, dict] = {}
        self._quota_breaker_tripped: bool = False
        self._update_thread: Optional[UpdateCheckThread] = None
        self._latest_update_info: Optional[UpdateInfo] = None
        # Active background job tracker: key=(kind, tid) -> (stage_text, start_epoch)
        self._running_jobs: Dict[Tuple[str, str], Tuple[str, float]] = {}
        self._populating_table = False
        self._log_expanded = True
        self._last_log_height = 125
        self._theme_palette: ThemePalette = get_theme_palette(self.cfg.theme)
        self._sw_state: Optional[bool] = None
        self._theme_actions: Dict[str, QAction] = {}
        self._activity_running = False
        self._import_worker: Optional[ImportIngestWorker] = None
        self._pending_import_batches: List[List[Tuple[str, str]]] = []
        self._import_dirty_count: int = 0
        self._closing: bool = False
        self._saving_state: bool = False
        self._spec_valid_cache: Dict[str, Tuple[str, bool]] = {}

        self.thread_pool = QThreadPool.globalInstance()
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))

        self.sw_worker = SolidWorksQueueWorker(dataclasses.replace(self.cfg))
        self.sw_worker.sw_connection_changed.connect(self._on_sw_connection_changed)
        self.sw_worker.task_started.connect(self._on_sw_started)
        self.sw_worker.task_log.connect(self._on_sw_log)
        self.sw_worker.task_finished.connect(self._on_sw_finished)
        self.sw_worker.task_failed.connect(self._on_sw_failed)

        self.setWindowTitle(f"蓝图转 SolidWorks 智能工作台 v{APP_VERSION} (Antigravity / Gemini + SolidWorks 2025/2026)")
        self.setAcceptDrops(True)
        self.resize(1540, 920)
        self._build_ui()
        self._load_saved_state()
        self._apply_theme(self.cfg.theme, save=False)
        self._refresh_selection_and_pipeline_counts()
        self._refresh_stop_button_state()
        self.sw_worker.start()

        # Live watcher polling `_antigravity_bridge/results` every 1.5s (active only in bridge mode)
        self.bridge_timer = QTimer(self)
        self.bridge_timer.setInterval(1500)
        self.bridge_timer.timeout.connect(self._poll_antigravity_bridge)
        self._sync_bridge_timer()

        # Live 1-second activity heartbeat so progress bar & table show elapsed seconds in real time
        self.activity_timer = QTimer(self)
        self.activity_timer.setInterval(1000)
        self.activity_timer.timeout.connect(self._tick_running_progress)
        self.activity_timer.start()

        # Silent startup check for new GitHub Release (3s after UI loads)
        if self.cfg.auto_check_updates:
            QTimer.singleShot(3000, lambda: self._check_for_updates(silent=True))

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_menu_bar(self):
        mb = self.menuBar()
        mb.clear()

        # 文件(&F)
        m_file = mb.addMenu("文件(&F)")
        act_import_files = QAction("导入图纸/CAD文件...", self)
        act_import_files.setShortcut(QKeySequence("Ctrl+O"))
        act_import_files.triggered.connect(self._import_files)
        m_file.addAction(act_import_files)

        act_import_folder = QAction("导入文件夹...", self)
        act_import_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        act_import_folder.triggered.connect(self._import_folder)
        m_file.addAction(act_import_folder)

        act_import_multi = QAction("多文件夹扫描导入...", self)
        act_import_multi.triggered.connect(lambda: self._open_multi_folder_import())
        m_file.addAction(act_import_multi)

        act_import_bom = QAction("导入 BOM 清单...", self)
        act_import_bom.triggered.connect(self._import_bom)
        m_file.addAction(act_import_bom)

        act_load_demo = QAction("加载示例样板", self)
        act_load_demo.triggered.connect(self._load_demo_presets)
        m_file.addAction(act_load_demo)

        m_file.addSeparator()

        act_export_xlsx = QAction("导出进度表 (.xlsx)...", self)
        act_export_xlsx.setShortcut(QKeySequence("Ctrl+E"))
        act_export_xlsx.triggered.connect(self._export_excel)
        m_file.addAction(act_export_xlsx)

        act_open_out = QAction("打开输出文件夹", self)
        act_open_out.triggered.connect(self._open_output_folder)
        m_file.addAction(act_open_out)

        m_file.addSeparator()

        act_exit = QAction("退出", self)
        act_exit.setShortcut(QKeySequence("Ctrl+Q"))
        act_exit.triggered.connect(self.close)
        m_file.addAction(act_exit)

        # 任务(&T)
        m_task = mb.addMenu("任务(&T)")
        act_sel_all = QAction("全选", self)
        act_sel_all.triggered.connect(lambda: self._batch_check("all"))
        m_task.addAction(act_sel_all)

        act_sel_none = QAction("取消全选", self)
        act_sel_none.triggered.connect(lambda: self._batch_check("none"))
        m_task.addAction(act_sel_none)

        act_sel_todo = QAction("仅选待办", self)
        act_sel_todo.triggered.connect(lambda: self._batch_check("todo"))
        m_task.addAction(act_sel_todo)

        m_task.addSeparator()

        act_remove = QAction("移除选中任务", self)
        act_remove.setShortcut(QKeySequence(Qt.Key.Key_Delete))
        # Scope to menu widget so Del never hijacks typing inside text editors;
        # real Del handling on the table uses a dedicated QShortcut on self.tbl.
        act_remove.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        act_remove.triggered.connect(self._remove_selected_task)
        m_task.addAction(act_remove)

        act_clear = QAction("清空任务列表", self)
        act_clear.triggered.connect(self._clear_tasks)
        m_task.addAction(act_clear)

        # 视图(&V)
        m_view = mb.addMenu("视图(&V)")
        self.act_toggle_log = QAction("显示执行日志面板", self)
        self.act_toggle_log.setCheckable(True)
        self.act_toggle_log.setChecked(self._log_expanded)
        self.act_toggle_log.toggled.connect(self._set_log_drawer_visible)
        m_view.addAction(self.act_toggle_log)

        m_view.addSeparator()
        self.menu_theme = m_view.addMenu("界面主题")
        self._theme_action_group = QActionGroup(self)
        self._theme_action_group.setExclusive(True)
        self._theme_actions = {}
        for tid in THEME_ORDER:
            act_t = QAction(THEMES[tid].label, self)
            act_t.setCheckable(True)
            act_t.setChecked(tid == self._theme_palette.id)
            act_t.triggered.connect(lambda checked=False, _tid=tid: self._apply_theme(_tid, save=True) if checked else None)
            self._theme_action_group.addAction(act_t)
            self.menu_theme.addAction(act_t)
            self._theme_actions[tid] = act_t

        # 工具(&L)
        m_tools = mb.addMenu("工具(&L)")
        act_reconnect = QAction("重连 SolidWorks", self)
        act_reconnect.triggered.connect(self.sw_worker.enqueue_check_connection)
        m_tools.addAction(act_reconnect)

        act_open_bridge = QAction("打开 Antigravity 桥接目录", self)
        act_open_bridge.triggered.connect(self._open_bridge_folder)
        m_tools.addAction(act_open_bridge)

        m_tools.addSeparator()

        act_settings = QAction("系统设置...", self)
        act_settings.setShortcut(QKeySequence("Ctrl+,"))
        act_settings.triggered.connect(lambda: self._open_settings(tab_index=0))
        m_tools.addAction(act_settings)

        # 帮助(&H)
        m_help = mb.addMenu("帮助(&H)")
        act_check_upd = QAction("检查更新", self)
        act_check_upd.triggered.connect(lambda: self._check_for_updates(silent=False))
        m_help.addAction(act_check_upd)

        act_about = QAction("关于", self)
        act_about.triggered.connect(self._show_about_dialog)
        m_help.addAction(act_about)

    def _build_toolbar(self):
        tb = QToolBar("主工具栏", self)
        tb.setObjectName("mainToolBar")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        self.main_toolbar = tb

        # Group 1 — Import
        import_menu = QMenu(tb)
        act_i_files = import_menu.addAction("导入图纸/CAD文件...")
        act_i_files.triggered.connect(self._import_files)
        act_i_folder = import_menu.addAction("导入文件夹...")
        act_i_folder.triggered.connect(self._import_folder)
        act_i_multi = import_menu.addAction("多文件夹扫描导入...")
        act_i_multi.triggered.connect(lambda: self._open_multi_folder_import())
        act_i_bom = import_menu.addAction("导入 BOM 清单...")
        act_i_bom.triggered.connect(self._import_bom)
        import_menu.addSeparator()
        act_i_demo = import_menu.addAction("加载示例样板")
        act_i_demo.triggered.connect(self._load_demo_presets)

        self.btn_import_menu = QToolButton(tb)
        self.btn_import_menu.setText("导入")
        self.btn_import_menu.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_import_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_import_menu.setIconSize(QSize(15, 15))
        self.btn_import_menu.setMenu(import_menu)
        self.btn_import_menu.setToolTip("点击导入图纸/CAD（支持 JPG/PNG/WMF/DWG/DXF/DWF/PDF），或展开更多导入选项")
        self.btn_import_menu.setFixedHeight(32)
        self.btn_import_menu.clicked.connect(self._import_files)
        tb.addWidget(self.btn_import_menu)

        tb.addSeparator()

        # Group 2 — Pipeline Execution
        self.btn_analyze_batch = QPushButton("1. 识图 (0)", tb)
        self.btn_analyze_batch.setObjectName("primaryBtn")
        self.btn_analyze_batch.setIconSize(QSize(15, 15))
        self.btn_analyze_batch.setFixedHeight(32)
        self.btn_analyze_batch.setToolTip("对已勾选且包含有效蓝图图片的任务执行 AI 并发识图")
        self.btn_analyze_batch.clicked.connect(self._run_batch_analyze)
        tb.addWidget(self.btn_analyze_batch)

        self.btn_sw_batch = QPushButton("2. SW建模出图 (0)", tb)
        self.btn_sw_batch.setObjectName("successBtn")
        self.btn_sw_batch.setIconSize(QSize(15, 15))
        self.btn_sw_batch.setFixedHeight(32)
        self.btn_sw_batch.setToolTip("将已勾选且已有规格 JSON 的任务依次排入 SolidWorks 建模与出图")
        self.btn_sw_batch.clicked.connect(self._run_batch_sw)
        tb.addWidget(self.btn_sw_batch)

        self.btn_qa_batch = QPushButton("3. 视觉 QA (0)", tb)
        self.btn_qa_batch.setIconSize(QSize(15, 15))
        self.btn_qa_batch.setFixedHeight(32)
        self.btn_qa_batch.setToolTip("对已勾选且已生成工程图预览的任务执行原图 vs 工程图视觉 QA")
        self.btn_qa_batch.clicked.connect(self._run_batch_qa)
        tb.addWidget(self.btn_qa_batch)

        self.chk_auto_chain = QCheckBox("自动串联", tb)
        self.chk_auto_chain.setFixedHeight(32)
        self.chk_auto_chain.setChecked(self.cfg.auto_build_sw_after_analyze)
        self.chk_auto_chain.setToolTip("勾选后，每完成一张蓝图识图即自动排入 SolidWorks 建模与出图流水线")
        self.chk_auto_chain.toggled.connect(self._on_auto_chain_toggled)
        tb.addWidget(self.chk_auto_chain)

        # Expanding spacer pushing Group 3 to the right edge
        spacer = QWidget(tb)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)

        # Group 3 — Engine & Settings
        self.cb_engine_bar = QComboBox(tb)
        self.cb_engine_bar.setFixedHeight(32)
        self.cb_engine_bar.setFixedWidth(168)
        self._engine_keys = list(AI_ENGINES.keys())
        for idx, k in enumerate(self._engine_keys):
            self.cb_engine_bar.addItem(ENGINE_SHORT_LABELS.get(k, k), k)
            self.cb_engine_bar.setItemData(idx, AI_ENGINES[k], Qt.ItemDataRole.ToolTipRole)
        cur_idx = self._engine_keys.index(self.cfg.ai_engine) if self.cfg.ai_engine in self._engine_keys else 0
        self.cb_engine_bar.setCurrentIndex(cur_idx)
        self.cb_engine_bar.setToolTip(AI_ENGINES.get(self.cfg.ai_engine, ""))
        self.cb_engine_bar.currentIndexChanged.connect(self._on_engine_switched)
        tb.addWidget(self.cb_engine_bar)

        self.btn_settings = QPushButton("设置", tb)
        self.btn_settings.setIconSize(QSize(15, 15))
        self.btn_settings.setFixedHeight(32)
        self.btn_settings.setToolTip("打开系统设置 (Ctrl+,)")
        self.btn_settings.clicked.connect(lambda: self._open_settings(tab_index=0))
        tb.addWidget(self.btn_settings)

    def _build_ui(self):
        self._build_menu_bar()
        self._build_toolbar()

        central = QWidget(self)
        self.setCentralWidget(central)
        main_vbox = QVBoxLayout(central)
        main_vbox.setContentsMargins(8, 6, 8, 4)
        main_vbox.setSpacing(6)

        # ---- Main 3-Pane Horizontal Splitter + Bottom Log Vertical Splitter ----
        self.v_split = QSplitter(Qt.Orientation.Vertical)
        h_split = QSplitter(Qt.Orientation.Horizontal)

        # === LEFT PANE: Task Queue Table ===
        left_panel = QWidget()
        left_vbox = QVBoxLayout(left_panel)
        left_vbox.setContentsMargins(0, 0, 0, 0)
        left_vbox.setSpacing(6)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(5)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索图号 / 名称...")
        self.ed_search.textChanged.connect(self._apply_table_filter)

        self.lbl_sel_count = QLabel("已选 0/0")
        self.lbl_sel_count.setObjectName("selectionBadge")

        sel_menu = QMenu(self)
        sel_menu.addAction("全选", lambda: self._batch_check("all"))
        sel_menu.addAction("取消全选", lambda: self._batch_check("none"))
        sel_menu.addAction("仅选待办", lambda: self._batch_check("todo"))
        self.btn_select_menu = QPushButton("选择")
        self.btn_select_menu.setIconSize(QSize(14, 14))
        self.btn_select_menu.setFixedHeight(28)
        self.btn_select_menu.setMenu(sel_menu)

        self.btn_remove_task = QPushButton("移除")
        self.btn_remove_task.setIconSize(QSize(14, 14))
        self.btn_remove_task.setFixedHeight(28)
        self.btn_remove_task.setToolTip("从列表中移除当前选中任务 (Del)")
        self.btn_remove_task.clicked.connect(self._remove_selected_task)

        filter_row.addWidget(self.ed_search, stretch=1)
        filter_row.addWidget(self.lbl_sel_count)
        filter_row.addWidget(self.btn_select_menu)
        filter_row.addWidget(self.btn_remove_task)
        left_vbox.addLayout(filter_row)

        self.group_filter_bar = QWidget()
        group_row = QHBoxLayout(self.group_filter_bar)
        group_row.setContentsMargins(0, 0, 0, 0)
        group_row.setSpacing(5)
        lbl_group_cap = QLabel("分组")
        lbl_group_cap.setObjectName("mutedLabel")
        self.cb_group_filter = QComboBox()
        self.cb_group_filter.setFixedHeight(26)
        self.cb_group_filter.currentIndexChanged.connect(self._apply_table_filter)
        group_row.addWidget(lbl_group_cap)
        group_row.addWidget(self.cb_group_filter, stretch=1)
        self.group_filter_bar.setVisible(False)
        left_vbox.addWidget(self.group_filter_bar)

        self.tbl = QTableWidget(0, 7)
        self.tbl.setHorizontalHeaderLabels(["选", "图号", "名称", "识图", "SW建模", "QA", "重量偏差"])
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl.customContextMenuRequested.connect(self._show_table_context_menu)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tbl.setColumnWidth(0, 30)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tbl.setColumnWidth(1, 74)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for col, w in [(3, 78), (4, 58), (5, 56), (6, 62)]:
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            self.tbl.setColumnWidth(col, w)
        self.tbl.itemSelectionChanged.connect(self._on_row_selected)
        self.tbl.itemChanged.connect(self._on_table_item_changed)
        self._del_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.tbl)
        self._del_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._del_shortcut.activated.connect(self._remove_selected_task)
        left_vbox.addWidget(self.tbl, stretch=1)
        h_split.addWidget(left_panel)

        # === CENTER PANE: Multi-Tab Visual Preview ===
        self.center_tabs = QTabWidget()
        self.center_tabs.setIconSize(QSize(15, 15))

        self.viewer_orig = ImageViewerWidget(
            allow_rotate=True,
            empty_hint="请从左侧选择或拖入扫描蓝图/CAD文件",
            palette=self._theme_palette,
        )
        self.viewer_orig.rotation_changed.connect(self._on_manual_rotation)
        self.center_tabs.addTab(self.viewer_orig, "原始蓝图")

        self.viewer_3d = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="尚未生成 3D 预览",
            palette=self._theme_palette,
        )
        self.center_tabs.addTab(self.viewer_3d, "3D 模型预览")

        self.viewer_drw = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="尚未生成工程图预览",
            palette=self._theme_palette,
        )
        self.center_tabs.addTab(self.viewer_drw, "国标工程图预览")

        tab_cmp = QWidget()
        vcmp = QVBoxLayout(tab_cmp)
        vcmp.setContentsMargins(4, 4, 4, 4)
        cmp_split = QSplitter(Qt.Orientation.Horizontal)
        self.viewer_cmp_left = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="原蓝图",
            palette=self._theme_palette,
        )
        self.viewer_cmp_right = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="SolidWorks 生成工程图",
            palette=self._theme_palette,
        )
        cmp_split.addWidget(self.viewer_cmp_left)
        cmp_split.addWidget(self.viewer_cmp_right)
        vcmp.addWidget(cmp_split, stretch=3)
        self.txt_qa_report = QPlainTextEdit()
        self.txt_qa_report.setReadOnly(True)
        self.txt_qa_report.setMaximumHeight(130)
        self.txt_qa_report.setPlaceholderText("视觉 QA 比对结果将显示在这里...")
        vcmp.addWidget(self.txt_qa_report, stretch=1)
        self.center_tabs.addTab(tab_cmp, "对照与质检")

        h_split.addWidget(self.center_tabs)

        # === RIGHT PANE: Structured Spec Inspector & Single-Item Actions ===
        right_panel = QWidget()
        right_vbox = QVBoxLayout(right_panel)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(6)

        grp_info = QGroupBox("当前零件摘要与物理校验")
        grp_info.setMinimumHeight(128)
        info_v = QVBoxLayout(grp_info)
        info_v.setSpacing(8)
        self.lbl_summary = QLabel("未选择任务")
        self.lbl_summary.setObjectName("summaryLabel")
        self.lbl_summary.setWordWrap(True)
        info_v.addWidget(self.lbl_summary)

        chip_row = QHBoxLayout()
        chip_row.setSpacing(5)
        self.artifact_chips: Dict[str, QPushButton] = {}
        for key, label in (
            ("sldprt", "SLDPRT"),
            ("step", "STEP"),
            ("slddrw", "SLDDRW"),
            ("pdf", "PDF"),
            ("dwg", "DWG"),
        ):
            chip = QPushButton(label)
            chip.setObjectName("artifactChip")
            chip.setFixedHeight(24)
            chip.setEnabled(False)
            chip.clicked.connect(lambda _checked=False, k=key: self._open_current_artifact(k))
            self.artifact_chips[key] = chip
            chip_row.addWidget(chip)

        self.btn_chip_dir = QPushButton("目录")
        self.btn_chip_dir.setObjectName("artifactChip")
        self.btn_chip_dir.setIconSize(QSize(13, 13))
        self.btn_chip_dir.setFixedHeight(24)
        self.btn_chip_dir.setToolTip("打开输出目录")
        self.btn_chip_dir.clicked.connect(self._open_output_folder)
        chip_row.addWidget(self.btn_chip_dir)
        chip_row.addStretch(1)
        info_v.addLayout(chip_row)
        right_vbox.addWidget(grp_info)

        lbl_single_cap = QLabel("当前选中零件操作")
        lbl_single_cap.setObjectName("sectionCaption")
        right_vbox.addWidget(lbl_single_cap)

        single_bar = QHBoxLayout()
        single_bar.setSpacing(6)
        self.btn_one_ai = QPushButton("单张识图")
        self.btn_one_ai.clicked.connect(self._run_single_analyze)
        self.btn_one_sw = QPushButton("单张 SW 建模")
        self.btn_one_sw.clicked.connect(self._run_single_sw)
        self.btn_one_qa = QPushButton("单张 QA")
        self.btn_one_qa.clicked.connect(self._run_single_qa)
        for b in (self.btn_one_ai, self.btn_one_sw, self.btn_one_qa):
            b.setFixedHeight(30)
            b.setIconSize(QSize(14, 14))
            b.setEnabled(False)
            single_bar.addWidget(b)
        right_vbox.addLayout(single_bar)

        self.spec_tabs = QTabWidget()

        tab_json = QWidget()
        vj = QVBoxLayout(tab_json)
        vj.setContentsMargins(4, 4, 4, 4)
        self.ed_spec_json = QPlainTextEdit()
        self.ed_spec_json.setObjectName("codeEditor")
        self.ed_spec_json.setPlaceholderText("识图生成的结构化 JSON 参数将显示在这里，可直接编辑后点击【应用 JSON 并校验】...")
        vj.addWidget(self.ed_spec_json, stretch=1)
        self.btn_apply_json = QPushButton("应用 JSON 并校验")
        self.btn_apply_json.setIconSize(QSize(14, 14))
        self.btn_apply_json.clicked.connect(self._apply_edited_spec)
        vj.addWidget(self.btn_apply_json)
        self.spec_tabs.addTab(tab_json, "结构化规格 JSON")

        tab_script = QWidget()
        vs = QVBoxLayout(tab_script)
        vs.setContentsMargins(4, 4, 4, 4)
        self.ed_custom_script = QPlainTextEdit()
        self.ed_custom_script.setObjectName("codeEditor")
        self.ed_custom_script.setPlaceholderText("仅当 category='custom_script' 时使用，可查看或手动微调 SolidWorks Python 代码...")
        vs.addWidget(self.ed_custom_script, stretch=1)
        btn_save_script = QPushButton("保存自定义脚本修改")
        btn_save_script.clicked.connect(self._apply_edited_script)
        vs.addWidget(btn_save_script)
        self.spec_tabs.addTab(tab_script, "自定义 SW 脚本")

        right_vbox.addWidget(self.spec_tabs, stretch=1)
        h_split.addWidget(right_panel)

        h_split.setSizes([445, 595, 420])
        self.v_split.addWidget(h_split)

        # === BOTTOM PANE: Collapsible Live Log + Contextual Stop ===
        self.log_panel = QWidget()
        self.log_panel.setMinimumHeight(80)
        log_v = QVBoxLayout(self.log_panel)
        log_v.setContentsMargins(0, 2, 0, 0)
        log_v.setSpacing(4)

        self.log_header = QWidget()
        self.log_header.setFixedHeight(32)
        prog_row = QHBoxLayout(self.log_header)
        prog_row.setContentsMargins(2, 0, 2, 0)
        prog_row.setSpacing(6)

        self.btn_toggle_log = QPushButton("执行日志")
        self.btn_toggle_log.setObjectName("logToggleBtn")
        self.btn_toggle_log.setIconSize(QSize(14, 14))
        self.btn_toggle_log.setFixedHeight(26)
        self.btn_toggle_log.setToolTip("折叠 / 展开执行日志面板")
        self.btn_toggle_log.clicked.connect(lambda: self._set_log_drawer_visible(not self._log_expanded))
        prog_row.addWidget(self.btn_toggle_log)

        self.lbl_activity = QLabel("空闲就绪")
        self.lbl_activity.setObjectName("activityLabel")
        self.lbl_activity.setProperty("running", "false")
        prog_row.addWidget(self.lbl_activity)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(240)
        prog_row.addWidget(self.progress_bar)

        prog_row.addStretch(1)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("dangerBtn")
        self.btn_stop.setIconSize(QSize(14, 14))
        self.btn_stop.setFixedHeight(26)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setToolTip("终止在途并发识图子进程并清空排队队列（仅在存在执行中或排队任务时可用）")
        self.btn_stop.clicked.connect(lambda: self._stop_queues())
        prog_row.addWidget(self.btn_stop)

        btn_clear_log = QPushButton("清空日志")
        btn_clear_log.setFixedHeight(26)
        btn_clear_log.clicked.connect(lambda: self.log_box.clear())
        prog_row.addWidget(btn_clear_log)
        log_v.addWidget(self.log_header)

        self.log_box = QPlainTextEdit()
        self.log_box.setObjectName("logBox")
        self.log_box.setReadOnly(True)
        log_v.addWidget(self.log_box, stretch=1)

        self.v_split.addWidget(self.log_panel)
        self.v_split.setSizes([635, self._last_log_height])
        main_vbox.addWidget(self.v_split, stretch=1)

        # ---- Streamlined Honest Status Bar ----
        sb = QStatusBar(self)
        self.setStatusBar(sb)

        self.btn_sw_status = QPushButton(
            "SolidWorks: 正在连接... [无头]" if self.cfg.sw_headless_mode else "SolidWorks: 正在连接..."
        )
        self.btn_sw_status.setObjectName("statusFlatBtn")
        self.btn_sw_status.setIconSize(QSize(14, 14))
        self.btn_sw_status.setFixedHeight(24)
        self._update_sw_status_tooltip()
        self.btn_sw_status.clicked.connect(self.sw_worker.enqueue_check_connection)

        self.lbl_bridge_status = QLabel("Antigravity 桥接监听中")
        self.lbl_bridge_status.setObjectName("bridgeStatus")

        self.btn_output_cfg = QPushButton("")
        self.btn_output_cfg.setObjectName("statusFlatBtn")
        self.btn_output_cfg.setIconSize(QSize(14, 14))
        self.btn_output_cfg.setFixedHeight(24)
        self.btn_output_cfg.clicked.connect(lambda: self._open_settings(tab_index=2))

        self.lbl_stats = QLabel("总计 0 | 识图 0 | SW 0 | QA 0")
        self.lbl_stats.setObjectName("mutedLabel")

        self.btn_version = QPushButton(f"v{APP_VERSION}")
        self.btn_version.setObjectName("statusFlatBtn")
        self.btn_version.setIconSize(QSize(14, 14))
        self.btn_version.setFixedHeight(24)
        self.btn_version.setToolTip("检查 GitHub Releases 最新版本并支持一键自动更新")
        self.btn_version.clicked.connect(lambda: self._check_for_updates(silent=False))
        self._refresh_engine_label()

        sb.addWidget(self.btn_sw_status)
        sb.addWidget(self.lbl_bridge_status)
        sb.addWidget(self.btn_output_cfg)
        sb.addPermanentWidget(self.lbl_stats)
        sb.addPermanentWidget(self.btn_version)

    def _refresh_theme_icons(self):
        p = self._theme_palette
        fg = p.text_secondary
        dis = p.text_disabled
        white = "#ffffff"

        if hasattr(self, "menu_theme"):
            self.menu_theme.setIcon(make_icon("palette", fg, disabled_color=dis, size=14))

        self.btn_import_menu.setIcon(make_icon("import", fg, disabled_color=dis, size=15))
        self.btn_analyze_batch.setIcon(make_icon("scan", white, disabled_color=dis, size=15))
        self.btn_sw_batch.setIcon(make_icon("cube", white, disabled_color=dis, size=15))
        self.btn_qa_batch.setIcon(make_icon("shield-check", fg, disabled_color=dis, size=15))
        self.btn_settings.setIcon(make_icon("settings", fg, disabled_color=dis, size=15))

        self.btn_select_menu.setIcon(make_icon("list-checks", fg, disabled_color=dis, size=14))
        self.btn_remove_task.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))

        for idx, name in enumerate(("blueprint", "cube", "drawing", "compare")):
            self.center_tabs.setTabIcon(idx, make_icon(name, fg, disabled_color=dis, size=15))

        self.btn_chip_dir.setIcon(make_icon("folder", p.chip_fg, disabled_color=dis, size=13))
        self.btn_one_ai.setIcon(make_icon("scan", fg, disabled_color=dis, size=14))
        self.btn_one_sw.setIcon(make_icon("cube", fg, disabled_color=dis, size=14))
        self.btn_one_qa.setIcon(make_icon("shield-check", fg, disabled_color=dis, size=14))
        self.btn_apply_json.setIcon(make_icon("check", fg, disabled_color=dis, size=14))

        chevron = "chevron-down" if self._log_expanded else "chevron-right"
        self.btn_toggle_log.setIcon(make_icon(chevron, fg, disabled_color=dis, size=14))
        self.btn_stop.setIcon(make_icon("stop", white, disabled_color=dis, size=14))

        sw_dot_color = p.sw_idle if self._sw_state is None else (p.sw_ok if self._sw_state else p.sw_err)
        self.btn_sw_status.setIcon(make_icon("dot", sw_dot_color, size=14))
        self.btn_output_cfg.setIcon(make_icon("export", fg, disabled_color=dis, size=14))

        if self._latest_update_info is not None:
            self.btn_version.setIcon(make_icon("download", white, disabled_color=dis, size=14))
        else:
            self.btn_version.setIcon(QIcon())

    def _apply_theme(self, theme_id: str, save: bool = True):
        palette = get_theme_palette(theme_id)
        self._theme_palette = palette
        self.cfg.theme = palette.id

        qss = get_theme_qss(palette.id)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qss)
        else:
            self.setStyleSheet(qss)

        for tid, act in self._theme_actions.items():
            act.blockSignals(True)
            act.setChecked(tid == palette.id)
            act.blockSignals(False)

        for viewer in (
            self.viewer_orig,
            self.viewer_3d,
            self.viewer_drw,
            self.viewer_cmp_left,
            self.viewer_cmp_right,
        ):
            viewer.apply_theme(palette)

        self._refresh_theme_icons()
        self._set_activity_running_style(self._activity_running)
        self._rebuild_table()

        if save:
            self.cfg.save()
            self.log(f"已切换界面主题：{palette.label}")

    def _set_activity_running_style(self, running: bool):
        self._activity_running = running
        self.lbl_activity.setProperty("running", "true" if running else "false")
        self.lbl_activity.style().unpolish(self.lbl_activity)
        self.lbl_activity.style().polish(self.lbl_activity)

    def _set_log_drawer_visible(self, expanded: bool):
        sizes = self.v_split.sizes()
        if not expanded and self._log_expanded and len(sizes) >= 2 and sizes[1] > 48:
            self._last_log_height = sizes[1]
        self._log_expanded = expanded
        self.log_box.setVisible(expanded)
        self.btn_toggle_log.setText("执行日志")
        chevron = "chevron-down" if expanded else "chevron-right"
        self.btn_toggle_log.setIcon(
            make_icon(chevron, self._theme_palette.text_secondary, disabled_color=self._theme_palette.text_disabled, size=14)
        )
        self.act_toggle_log.blockSignals(True)
        self.act_toggle_log.setChecked(expanded)
        self.act_toggle_log.blockSignals(False)

        total_h = max(sum(sizes), self.v_split.height(), 400)
        if expanded:
            self.log_panel.setMinimumHeight(80)
            self.log_panel.setMaximumHeight(16777215)
            target_h = max(90, self._last_log_height)
            self.v_split.setSizes([max(200, total_h - target_h), target_h])
        else:
            header_h = 36
            self.log_panel.setMinimumHeight(header_h)
            self.log_panel.setMaximumHeight(header_h)
            self.v_split.setSizes([max(200, total_h - header_h), header_h])

    def _open_path_external(self, path: str, label: str):
        try:
            os.startfile(path)
        except OSError as e:
            self.log(f"[打开失败] {label} ({path}): {e}")
            QMessageBox.warning(self, "无法打开文件", f"无法打开 {label}：\n{path}\n\n{e}")

    def _open_bridge_folder(self):
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        self._open_path_external(str(dirs["root"]), "Antigravity 桥接目录")

    def _show_about_dialog(self):
        QMessageBox.about(
            self,
            f"关于 {APP_NAME}",
            f"<b>{APP_NAME}</b> v{APP_VERSION}<br><br>"
            "将扫描蓝图、AutoCAD 图纸与 BOM 清单转换为参数化 SolidWorks 零件与国标工程图。<br>"
            "支持 Antigravity CLI、Antigravity 桥接协作与 Gemini API。",
        )

    def _refresh_engine_label(self):
        self.cb_engine_bar.setToolTip(AI_ENGINES.get(self.cfg.ai_engine, self.cfg.ai_engine))
        self.lbl_bridge_status.setVisible(self.cfg.ai_engine == "antigravity_bridge")
        out_name = Path(self.cfg.output_dir).name or self.cfg.output_dir
        self.btn_output_cfg.setText(f"导出: {self.cfg.export_summary_text()} → {out_name}")
        self.btn_output_cfg.setToolTip(
            f"主输出路径：{self.cfg.output_dir}\n"
            f"3D 零件路径：{self.cfg.resolve_parts_dir()}\n"
            f"工程图路径：{self.cfg.resolve_drawings_dir()}\n"
            f"点击修改保存位置与导出文件类型"
        )

    def _sync_bridge_timer(self) -> None:
        if not hasattr(self, "bridge_timer"):
            return
        if self.cfg.ai_engine == "antigravity_bridge" and not self._closing:
            if not self.bridge_timer.isActive():
                self.bridge_timer.start()
        else:
            if self.bridge_timer.isActive():
                self.bridge_timer.stop()

    def _on_engine_switched(self, idx: int):
        eng = self.cb_engine_bar.itemData(idx)
        if eng:
            self.cfg.ai_engine = eng
            self.cfg.save()
            self._sync_bridge_timer()
            self._refresh_engine_label()
            self.log(f"已切换识图引擎为：{AI_ENGINES.get(eng, eng)}")

    def _on_auto_chain_toggled(self, checked: bool):
        self.cfg.auto_build_sw_after_analyze = checked
        self.cfg.save()
        self.log(f"已{'开启' if checked else '关闭'}【识图完成自动排入 SolidWorks 建模出图】全自动流水线。")

    # ------------------------------------------------------------------
    # Logging & Persistence
    # ------------------------------------------------------------------
    def log(self, msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{ts}] {msg}")
        sb = self.log_box.verticalScrollBar()
        if sb:
            sb.setValue(sb.maximum())

    def _set_job_running(self, kind: str, tid: str, stage: str, reset_start: bool = False):
        key = (kind, tid)
        if key not in self._running_jobs or reset_start:
            self._running_jobs[key] = (stage, time.time())
        else:
            self._running_jobs[key] = (stage, self._running_jobs[key][1])
        self._tick_running_progress()

    def _clear_job_running(self, kind: str, tid: str):
        self._running_jobs.pop((kind, tid), None)
        self._tick_running_progress()

    def _has_active_or_queued_jobs(self) -> bool:
        if self._running_jobs:
            return True
        if self._import_worker is not None and self._import_worker.isRunning():
            return True
        if self._pending_import_batches:
            return True
        for t in self.tasks:
            for status in (t.analyze_status, t.sw_status, t.qa_status):
                if any(tok in status for tok in ACTIVE_STATUS_TOKENS):
                    return True
        return False

    def _refresh_stop_button_state(self):
        if hasattr(self, "btn_stop"):
            self.btn_stop.setEnabled(self._has_active_or_queued_jobs())

    def _tick_running_progress(self):
        self._refresh_stop_button_state()
        if not self._running_jobs:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            total = len(self.tasks)
            sw_done = sum(1 for t in self.tasks if "完成" in t.sw_status)
            pct = int(sw_done / total * 100) if total else 0
            self.lbl_activity.setText(f"就绪 · SW 完成 {sw_done}/{total}")
            self._set_activity_running_style(False)
            self.progress_bar.setFormat("%p%")
            self.progress_bar.setValue(pct)
            return

        # Show live animated progress bar + bright ticking stage label right beside it!
        if self.progress_bar.maximum() != 0:
            self.progress_bar.setRange(0, 0)
        now = time.time()
        items = list(self._running_jobs.items())
        (k0, tid0), (stage0, t_start0) = items[0]
        if k0 == "import":
            dno0 = "导入解析"
        else:
            dno0 = self.task_map[tid0].drawing_number if tid0 in self.task_map else tid0
        el0 = max(0, int(now - t_start0))
        extra = f" 等 {len(items)} 项并发中" if len(items) > 1 else ""
        self.lbl_activity.setText(f"运行中 · {dno0}{extra} · {stage0} ({el0}s)")
        self._set_activity_running_style(True)

        # Update table status cell text live with compact elapsed seconds
        for (kind, tid), (stage, t_start) in items:
            if kind == "import":
                continue
            el = max(0, int(now - t_start))
            col = 3 if kind == "ai" else (4 if kind == "sw" else 5)
            tag = "脚本" if "脚本" in stage else ("扶正" if "扶正" in stage else ("建模" if kind == "sw" else ("质检" if kind == "qa" else "识图")))
            live_txt = f"{tag} {el}s"
            for r, task in enumerate(self.tasks):
                if task.task_id == tid:
                    cell = self.tbl.item(r, col)
                    if cell:
                        cell.setText(live_txt)
                    break

    def _state_file(self) -> Path:
        out_dir = Path(self.cfg.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / "bp2sw_project_state.json"

    def _save_state(self):
        if self._saving_state:
            return
        self._saving_state = True
        try:
            payload = [t.model_dump() for t in self.tasks]
            atomic_write_text(
                self._state_file(),
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:
            try:
                self.log(f"[状态保存失败] {e}")
            except Exception:
                pass
        finally:
            self._saving_state = False

    def _load_saved_state(self):
        sf = self._state_file()
        if sf.exists():
            try:
                raw = json.loads(sf.read_text(encoding="utf-8"))
                normalized = 0
                for item in raw:
                    t = TaskRecord.model_validate(item)
                    if _normalize_loaded_task_statuses(t):
                        normalized += 1
                    self.tasks.append(t)
                    self.task_map[t.task_id] = t
                self._rebuild_table()
                self._refresh_stop_button_state()
                extra = f"（已重置 {normalized} 项遗留瞬态状态）" if normalized else ""
                self.log(f"已恢复上次项目进度：{len(self.tasks)} 张图纸。{extra}")
            except Exception as e:
                self.log(f"加载上次状态跳过: {e}")

    # ------------------------------------------------------------------
    # Antigravity Real-Time Bridge Watcher
    # ------------------------------------------------------------------
    def _poll_antigravity_bridge(self):
        try:
            specs, qas, errs = AntigravityBridgeManager.poll_results(self.cfg.output_dir)
        except Exception:
            return

        for err in errs:
            self.log(f"[桥接警告] {err}")

        for res in specs:
            # Match by task_id first, then fallback to normalized drawing_number!
            t = self.task_map.get(res.task_id)
            if t is None:
                norm_d = normalize_drawing_no(res.drawing_number)
                t = next((x for x in self.tasks if normalize_drawing_no(x.drawing_number) == norm_d), None)
            if t is None:
                # Auto-add new task if Antigravity produced one not yet in table
                t = TaskRecord(
                    task_id=res.task_id,
                    drawing_number=res.spec.drawing_number,
                    part_name=res.spec.part_name,
                    material=res.spec.material,
                    bom_weight_kg=res.spec.blueprint_weight_kg,
                    image_path="",
                    rotation_deg=res.applied_rotation_deg,
                )
                self.tasks.append(t)
                self.task_map[t.task_id] = t
                self._rebuild_table()

            val = validate_blueprint_spec(res.spec)
            t.spec_json = res.spec.model_dump_json(indent=2)
            t.rotation_deg = res.applied_rotation_deg
            t.drawing_number = res.spec.drawing_number or t.drawing_number
            t.part_name = res.spec.part_name or t.part_name
            t.material = res.spec.material or t.material
            if res.spec.blueprint_weight_kg is not None:
                t.bom_weight_kg = res.spec.blueprint_weight_kg
            if res.custom_script:
                t.custom_script = res.custom_script
            t.calculated_mass_kg = val.estimated_mass_kg
            t.mass_diff_pct = val.mass_diff_pct
            all_warns = list(res.spec.warnings) + list(val.warnings)
            t.analyze_status = "完成(AGY)" if not all_warns else "待复核(AGY)"
            t.notes = "；".join(all_warns) if all_warns else f"AGY识别完成({res.spec.category})"
            self._refresh_task_row(t.task_id)
            self.log(
                f"[Antigravity并发回传] {t.drawing_number} {t.part_name} | 类别={res.spec.category} | 理论重={val.estimated_mass_kg}kg"
            )

            # Auto-trigger SolidWorks queue if user opted into streaming pipeline!
            if self.cfg.auto_build_sw_after_analyze:
                self._dispatch_sw([t])

        for qa in qas:
            t = self.task_map.get(qa.task_id)
            if t is None and qa.drawing_number:
                norm_d = normalize_drawing_no(qa.drawing_number)
                t = next((x for x in self.tasks if normalize_drawing_no(x.drawing_number) == norm_d), None)
            if t:
                self._on_qa_finished(t.task_id, qa.report)

    # ------------------------------------------------------------------
    # Import & Preset Loading
    # ------------------------------------------------------------------
    def _add_image_paths(
        self,
        paths: List[str],
        *,
        source_groups: Optional[Dict[str, str]] = None,
    ):
        existing_sources = {
            os.path.normcase(os.path.abspath(t.source_path or t.image_path))
            for t in self.tasks
            if (t.source_path or t.image_path)
        }
        norm_groups: Dict[str, str] = {}
        if source_groups:
            for k, v in source_groups.items():
                if k:
                    norm_groups[os.path.normcase(os.path.abspath(k))] = v

        new_items: List[Tuple[str, str]] = []
        seen_in_batch = set()
        for p in paths:
            ap = os.path.abspath(p)
            key = os.path.normcase(ap)
            if key in existing_sources or key in seen_in_batch:
                continue
            seen_in_batch.add(key)
            group = norm_groups.get(key, "")
            if not group and source_groups and p in source_groups:
                group = source_groups[p]
            new_items.append((ap, group))

        if not new_items:
            return

        has_non_raster = any(Path(ap).suffix.lower() not in RASTER_EXTS for ap, _grp in new_items)
        if has_non_raster:
            self._pending_import_batches.append(new_items)
            self._start_next_import_batch()
            self._refresh_stop_button_state()
            return

        added = 0
        failed = 0
        for ap, group in new_items:
            try:
                ing = ingest_source_file(ap, self.cfg.output_dir)
            except Exception as e:
                failed += 1
                self.log(f"[导入失败] {Path(ap).name}: {e}")
                continue

            dno = guess_drawing_no_from_filename(ap)
            norm = normalize_drawing_no(dno)
            bom_hit = self.bom_data.get(norm, {})
            note_init = ing.vector_summary[:180] if ing.vector_summary else ""
            task = TaskRecord(
                task_id=str(uuid.uuid4())[:8],
                drawing_number=bom_hit.get("drawing_number") or dno,
                part_name=bom_hit.get("part_name", ""),
                material=bom_hit.get("material", ""),
                bom_qty=bom_hit.get("qty", ""),
                bom_weight_kg=bom_hit.get("weight_kg"),
                image_path=ing.render_png_path,
                source_path=ing.source_path,
                source_kind=ing.source_kind,
                source_group=group,
                dxf_path=ing.dxf_path,
                vector_summary=ing.vector_summary,
                notes=note_init,
            )
            self.tasks.append(task)
            self.task_map[task.task_id] = task
            existing_sources.add(os.path.normcase(ap))
            added += 1

        if added:
            self._rebuild_table()
            self._save_state()
            self.log(f"已导入 {added} 份图纸/CAD文件（失败 {failed}，当前共 {len(self.tasks)} 项）。")

    def _start_next_import_batch(self) -> None:
        if self._import_worker is not None and self._import_worker.isRunning():
            return
        if not self._pending_import_batches:
            return
        items = self._pending_import_batches.pop(0)
        self._import_dirty_count = 0
        worker = ImportIngestWorker(items, self.cfg.output_dir, self.bom_data, parent=self)
        worker.progress.connect(self._on_import_progress)
        worker.item_ready.connect(self._on_import_item_ready)
        worker.item_failed.connect(self._on_import_item_failed)
        worker.batch_finished.connect(self._on_import_batch_finished)
        self._import_worker = worker
        self._set_job_running("import", "__import__", f"0/{len(items)} 准备解析...", reset_start=True)
        self.log(f"[导入解析] 后台开始解析 {len(items)} 份图纸/CAD文件...")
        worker.start()

    def _on_import_progress(self, done: int, total: int, name: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self._set_job_running("import", "__import__", f"{done}/{total} · {name}", reset_start=False)

    def _on_import_item_ready(self, task: TaskRecord) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        worker = self._import_worker
        if worker is None or (self.sender() is not None and self.sender() is not worker) or worker.is_cancelled():
            return
        src = task.source_path or task.image_path
        if src:
            key = os.path.normcase(os.path.abspath(src))
            for existing in self.tasks:
                esrc = existing.source_path or existing.image_path
                if esrc and os.path.normcase(os.path.abspath(esrc)) == key:
                    return
        self._enrich_task_from_bom(task, overwrite_existing=False)
        self.tasks.append(task)
        self.task_map[task.task_id] = task
        self._import_dirty_count += 1
        if task.source_kind != "image":
            self.log(f"[导入完成] {Path(src).name if src else task.drawing_number} [{task.source_kind.upper()}]")
        if self._import_dirty_count >= 10:
            self._import_dirty_count = 0
            self._rebuild_table()

    def _on_import_item_failed(self, name: str, err: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self.log(f"[导入失败] {name}: {err}")

    def _on_import_batch_finished(self, added: int, failed: int, cancelled: bool) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        old_worker = self._import_worker
        self._import_worker = None
        if old_worker is not None:
            old_worker.wait(2000)
            old_worker.deleteLater()
        self._clear_job_running("import", "__import__")
        self._import_dirty_count = 0
        self._rebuild_table()
        self._save_state()
        status_note = "（已取消）" if cancelled else ""
        self.log(f"后台导入结束{status_note}：新增 {added} 份，失败 {failed} 份（当前共 {len(self.tasks)} 项）。")
        if not self._closing and self._pending_import_batches:
            self._start_next_import_batch()
        self._refresh_stop_button_state()

    def _prune_tasks_outside(self, keep_keys: Set[str]) -> Tuple[bool, int]:
        to_remove = [t for t in self.tasks if _task_source_key(t) not in keep_keys]
        if not to_remove:
            return True, 0
        has_active = (
            any(self._is_task_active(t) for t in to_remove)
            or (self._import_worker is not None and self._import_worker.isRunning())
            or bool(self._pending_import_batches)
        )
        if has_active:
            ans = QMessageBox.question(
                self,
                "切换文件夹确认",
                f"当前有后台任务正在运行或排队，清理 {len(to_remove)} 项旧任务将先停止排队中的任务（不删除磁盘文件），是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return False, 0
            self._stop_queues(reason="切换导入文件夹，已停止旧队列并准备清理非当前目录任务。")
        remove_ids = {t.task_id for t in to_remove}
        self.tasks = [t for t in self.tasks if t.task_id not in remove_ids]
        for tid in remove_ids:
            self.task_map.pop(tid, None)
            self._pending_reanalyze_snapshots.pop(tid, None)
        if self.current_task_id in remove_ids:
            self.current_task_id = None
        if self.bom_data:
            keep_dnos = {
                normalize_drawing_no(
                    t.drawing_number or guess_drawing_no_from_filename(t.source_path or t.image_path)
                )
                for t in self.tasks
            }
            self.bom_data = {k: v for k, v in self.bom_data.items() if k in keep_dnos}
        self._rebuild_table()
        self._save_state()
        self.log(f"已清理非本次导入文件夹的旧任务 {len(to_remove)} 项（不删除磁盘文件）。")
        return True, len(to_remove)

    def _open_multi_folder_import(
        self,
        initial_folders: Optional[List[str]] = None,
        *,
        dropped_boms: Optional[List[str]] = None,
    ) -> bool:
        dlg = MultiFolderImportDialog(
            initial_folders=initial_folders,
            last_dir=self.cfg.last_import_dir,
            parent=self,
            palette=self._theme_palette,
            existing_task_keys=[_task_source_key(t) for t in self.tasks],
        )
        try:
            if not dlg.exec():
                return False
            roots = dlg.root_folders()
            selected = dlg.selected_files()
            paths = [f.path for f in selected]
            groups = {
                os.path.normcase(os.path.abspath(f.path)): f.source_group
                for f in selected
            }
            selected_keys = set(groups.keys())

            if dlg.replace_outside_tasks():
                ok, _removed = self._prune_tasks_outside(selected_keys)
                if not ok:
                    return False

            if roots:
                self.cfg.last_import_dir = roots[-1]
                self.cfg.save()

            groups_changed = False
            for t in self.tasks:
                key = _task_source_key(t)
                if key in groups and t.source_group != groups[key]:
                    t.source_group = groups[key]
                    groups_changed = True
            if groups_changed:
                self._rebuild_table()
                self._save_state()

            loaded_boms: Set[str] = set()
            for xlsx in dropped_boms or []:
                self._import_bom_path(xlsx, interactive=False)
                loaded_boms.add(os.path.normcase(os.path.abspath(xlsx)))
            bom_path = dlg.selected_bom_path()
            if bom_path and os.path.normcase(os.path.abspath(bom_path)) not in loaded_boms:
                self._import_bom_path(bom_path, interactive=False)

            if paths:
                self._add_image_paths(paths, source_groups=groups)
            return True
        finally:
            dlg.deleteLater()

    def _import_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择蓝图或 CAD 文件 (支持图片/WMF/DWG/DXF/DWF/PDF)",
            self.cfg.last_import_dir,
            "全部支持图纸 (*.jpg *.jpeg *.png *.bmp *.tif *.tiff *.webp *.wmf *.emf *.dwg *.dxf *.dwf *.dwfx *.pdf);;"
            "AutoCAD / 矢量 CAD (*.dwg *.dxf *.dwf *.dwfx);;"
            "Windows 图元 / PDF (*.wmf *.emf *.pdf);;"
            "扫描蓝图图片 (*.jpg *.jpeg *.png *.bmp *.tif *.tiff *.webp)",
        )
        if files:
            self.cfg.last_import_dir = str(Path(files[0]).parent)
            self.cfg.save()
            self._add_image_paths(files)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            local_paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            media, boms, dirs = filter_dropped_paths(local_paths)
            if media or boms or dirs:
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        local_paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        media, boms, dirs = filter_dropped_paths(local_paths)
        if not (media or boms or dirs):
            event.ignore()
            return
        if dirs:
            self._open_multi_folder_import(initial_folders=dirs, dropped_boms=boms)
        elif boms:
            for xlsx in boms:
                self._import_bom_path(xlsx, interactive=False)
        if media:
            self._add_image_paths(media)
        event.acceptProposedAction()

    def _import_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择蓝图/CAD文件夹", self.cfg.last_import_dir)
        if not folder:
            return
        self._open_multi_folder_import(initial_folders=[folder])

    def _enrich_task_from_bom(self, task: TaskRecord, *, overwrite_existing: bool = False) -> bool:
        if not self.bom_data:
            return False
        norm = normalize_drawing_no(
            task.drawing_number or guess_drawing_no_from_filename(task.source_path or task.image_path)
        )
        b = self.bom_data.get(norm)
        if not b:
            return False
        changed = False
        if overwrite_existing:
            if b.get("drawing_number") and task.drawing_number != b["drawing_number"]:
                task.drawing_number = b["drawing_number"]
                changed = True
            if b.get("part_name") and task.part_name != b["part_name"]:
                task.part_name = b["part_name"]
                changed = True
            if b.get("material") and task.material != b["material"]:
                task.material = b["material"]
                changed = True
            if b.get("qty") and task.bom_qty != b["qty"]:
                task.bom_qty = b["qty"]
                changed = True
            if b.get("weight_kg") is not None and task.bom_weight_kg != b["weight_kg"]:
                task.bom_weight_kg = b["weight_kg"]
                changed = True
        else:
            if not task.part_name and b.get("part_name"):
                task.part_name = b["part_name"]
                changed = True
            if not task.material and b.get("material"):
                task.material = b["material"]
                changed = True
            if not task.bom_qty and b.get("qty"):
                task.bom_qty = b["qty"]
                changed = True
            if task.bom_weight_kg is None and b.get("weight_kg") is not None:
                task.bom_weight_kg = b["weight_kg"]
                changed = True
        return changed

    def _import_folder_path(self, folder: str, *, replace_outside: bool = False):
        if not folder or not os.path.isdir(folder):
            return

        scan = scan_folders([folder])
        if scan.skipped_junk_dirs or scan.skipped_junk_files:
            self.log(
                f"已自动过滤垃圾目录 {scan.skipped_junk_dirs} 个 / 文件 {scan.skipped_junk_files} 个（__MACOSX / ._*）。"
            )

        found: List[str] = []
        source_groups: Dict[str, str] = {}
        for root_node in scan.roots:
            for sf in root_node.iter_files():
                found.append(sf.path)
                source_groups[os.path.normcase(os.path.abspath(sf.path))] = sf.source_group

        if replace_outside:
            ok, _removed = self._prune_tasks_outside(set(source_groups.keys()))
            if not ok:
                return

        self.cfg.last_import_dir = folder
        self.cfg.save()

        auto_bom = scan.bom_candidates[0] if scan.bom_candidates else None
        if auto_bom and (replace_outside or not self.bom_data):
            try:
                self.bom_data = load_bom_excel(auto_bom)
                self.log(f"已自动识别并加载 BOM 表: {os.path.basename(auto_bom)} ({len(self.bom_data)} 项)")
            except Exception as e:
                self.log(f"自动解析 BOM 失败: {e}")

        self._add_image_paths(found, source_groups=source_groups)
        # Also enrich any already-loaded tasks with newly found BOM info!
        if self.bom_data:
            enriched = sum(
                1 for t in self.tasks if self._enrich_task_from_bom(t, overwrite_existing=False)
            )
            if enriched:
                self._rebuild_table()
                self._save_state()

    def _import_bom(self):
        xlsx, _ = QFileDialog.getOpenFileName(
            self, "选择 BOM 清单 Excel", self.cfg.last_import_dir, "Excel Files (*.xlsx)"
        )
        if not xlsx:
            return
        self._import_bom_path(xlsx, interactive=True)

    def _import_bom_path(self, xlsx: str, interactive: bool = True):
        try:
            self.bom_data = load_bom_excel(xlsx)
            matched = 0
            for t in self.tasks:
                norm = normalize_drawing_no(
                    t.drawing_number or guess_drawing_no_from_filename(t.source_path or t.image_path)
                )
                if norm in self.bom_data:
                    self._enrich_task_from_bom(t, overwrite_existing=True)
                    matched += 1
            self._rebuild_table()
            self._save_state()
            self.log(f"BOM 导入成功：{len(self.bom_data)} 条记录，已匹配当前列表 {matched} 项。")
        except Exception as e:
            self.log(f"BOM 导入失败 ({os.path.basename(xlsx)}): {e}")
            if interactive:
                QMessageBox.warning(self, "BOM 导入失败", str(e))

    def _load_demo_presets(self):
        presets = get_demo_presets()
        added = 0
        for dno, (spec, rot, img_path) in presets.items():
            target = next((t for t in self.tasks if normalize_drawing_no(t.drawing_number) == normalize_drawing_no(dno)), None)
            val = validate_blueprint_spec(spec)
            if target is None:
                target = TaskRecord(
                    task_id=str(uuid.uuid4())[:8],
                    drawing_number=spec.drawing_number,
                    part_name=spec.part_name,
                    material=spec.material,
                    bom_weight_kg=spec.blueprint_weight_kg,
                    image_path=img_path if os.path.exists(img_path) else "",
                    rotation_deg=rot,
                )
                self.tasks.append(target)
                self.task_map[target.task_id] = target
                added += 1
            else:
                target.rotation_deg = rot
                if not target.image_path and os.path.exists(img_path):
                    target.image_path = img_path

            target.part_name = spec.part_name
            target.material = spec.material
            target.bom_weight_kg = spec.blueprint_weight_kg
            target.spec_json = spec.model_dump_json(indent=2)
            target.analyze_status = "已核对(样板)"
            target.calculated_mass_kg = val.estimated_mass_kg
            target.mass_diff_pct = val.mass_diff_pct

        self._rebuild_table()
        self._save_state()
        if self.tbl.rowCount() > 0:
            self.tbl.selectRow(0)
        self.log(f"已加载 3 个离线示例样板预设（新增 {added} 项），可直接点击【2. SW建模出图】测试。")

    # ------------------------------------------------------------------
    # Table Management & Selection
    # ------------------------------------------------------------------
    def _rebuild_table(self):
        prev_tid = self.current_task_id
        checked_by_id: Dict[str, Qt.CheckState] = {}
        for r in range(self.tbl.rowCount()):
            it = self.tbl.item(r, 0)
            if it is not None:
                tid = it.data(Qt.ItemDataRole.UserRole)
                if tid is not None:
                    checked_by_id[str(tid)] = it.checkState()
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            self.tbl.setRowCount(len(self.tasks))
            for row, t in enumerate(self.tasks):
                chk_state = checked_by_id.get(t.task_id, Qt.CheckState.Checked)
                self._populate_row(row, t, keep_checked=True, chk_state=chk_state)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_group_filter_items()
        self._apply_table_filter()
        self._update_stats()
        self._refresh_stop_button_state()
        restored = False
        if prev_tid:
            for r, t in enumerate(self.tasks):
                if t.task_id == prev_tid:
                    self.tbl.selectRow(r)
                    restored = True
                    break
        if not restored:
            self.current_task_id = None
            self._clear_task_details()

    def _style_for_status(self, text: str) -> Optional[Tuple[QColor, QColor]]:
        p = self._theme_palette
        if any(k in text for k in ("完成", "通过", "已核对")):
            return QColor(p.badge_ok_bg), QColor(p.badge_ok_fg)
        if any(k in text for k in ("失败", "错误", "未通过")):
            return QColor(p.badge_err_bg), QColor(p.badge_err_fg)
        if any(k in text for k in ("中", "排队", "执行", "等待AGY")):
            return QColor(p.badge_run_bg), QColor(p.badge_run_fg)
        if any(k in text for k in ("警告", "待复核", "存疑")):
            return QColor(p.badge_warn_bg), QColor(p.badge_warn_fg)
        return None

    def _populate_row(
        self,
        row: int,
        t: TaskRecord,
        keep_checked: bool = False,
        chk_state: Optional[Qt.CheckState] = None,
    ):
        prev_flag = self._populating_table
        prev_block = self.tbl.blockSignals(True)
        self._populating_table = True
        p = self._theme_palette
        try:
            if chk_state is None:
                old_chk = self.tbl.item(row, 0)
                chk_state = old_chk.checkState() if (keep_checked and old_chk is not None) else Qt.CheckState.Checked
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk.setCheckState(chk_state)
            chk.setData(Qt.ItemDataRole.UserRole, t.task_id)
            self.tbl.setItem(row, 0, chk)

            diff_str = f"{t.mass_diff_pct:+.1f}%" if t.mass_diff_pct is not None else "-"
            tip_lines: List[str] = []
            if t.source_group:
                tip_lines.append(f"分组: {t.source_group}")
            if t.source_path:
                tip_lines.append(f"源文件: {t.source_path}")
            row_tip = "\n".join(tip_lines)
            vals = [t.drawing_number, t.part_name or (Path(t.image_path).stem if t.image_path else "-"), t.analyze_status, t.sw_status, t.qa_status, diff_str]
            for c_off, val in enumerate(vals, start=1):
                it = QTableWidgetItem(str(val))
                if c_off in (1, 2) and row_tip:
                    it.setToolTip(row_tip)
                if c_off in (3, 4, 5):
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    style = self._style_for_status(str(val))
                    if style is not None:
                        bg, fg = style
                        it.setBackground(QBrush(bg))
                        it.setForeground(QBrush(fg))
                elif c_off == 6:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if t.mass_diff_pct is not None and abs(t.mass_diff_pct) > 25:
                        it.setBackground(QBrush(QColor(p.badge_warn_bg)))
                        it.setForeground(QBrush(QColor(p.badge_warn_fg)))
                self.tbl.setItem(row, c_off, it)
        finally:
            self.tbl.blockSignals(prev_block)
            self._populating_table = prev_flag

    def _on_table_item_changed(self, item: QTableWidgetItem):
        if self._populating_table or item is None or item.column() != 0:
            return
        self._refresh_selection_and_pipeline_counts()

    def _has_valid_spec(self, task: TaskRecord) -> bool:
        raw = task.spec_json or ""
        if not raw.strip():
            self._spec_valid_cache.pop(task.task_id, None)
            return False
        cached = self._spec_valid_cache.get(task.task_id)
        if cached is not None and len(cached[0]) == len(raw) and cached[0] == raw:
            return cached[1]
        is_valid = task.get_spec() is not None
        self._spec_valid_cache[task.task_id] = (raw, is_valid)
        return is_valid

    def _refresh_selection_and_pipeline_counts(self):
        visible_count = 0
        checked: List[TaskRecord] = []
        for r, t in enumerate(self.tasks):
            if self.tbl.isRowHidden(r):
                continue
            visible_count += 1
            it = self.tbl.item(r, 0)
            if it and it.checkState() == Qt.CheckState.Checked:
                checked.append(t)

        n_ai = sum(1 for t in checked if t.image_path and os.path.exists(t.image_path))
        n_sw = sum(1 for t in checked if self._has_valid_spec(t))
        n_qa = sum(
            1
            for t in checked
            if t.preview_drw_path and os.path.exists(t.preview_drw_path)
            and t.image_path and os.path.exists(t.image_path)
        )
        self.lbl_sel_count.setText(f"已选 {len(checked)}/{visible_count}")
        self.btn_analyze_batch.setText(f"1. 识图 ({n_ai})")
        self.btn_sw_batch.setText(f"2. SW建模出图 ({n_sw})")
        self.btn_qa_batch.setText(f"3. 视觉 QA ({n_qa})")

    def _refresh_task_row(self, tid: str):
        for r, t in enumerate(self.tasks):
            if t.task_id == tid:
                self._populate_row(r, t, keep_checked=True)
                break
        if self.current_task_id == tid and tid in self.task_map:
            self._show_task_details(self.task_map[tid])
        self._update_stats()
        self._refresh_stop_button_state()
        self._save_state()

    def _refresh_group_filter_items(self):
        if not hasattr(self, "cb_group_filter"):
            return
        counts: Dict[str, int] = {}
        for t in self.tasks:
            grp = (t.source_group or "").strip()
            if grp:
                counts[grp] = counts.get(grp, 0) + 1
        prev_group = str(self.cb_group_filter.currentData() or "")
        self.cb_group_filter.blockSignals(True)
        try:
            self.cb_group_filter.clear()
            if not counts:
                self.group_filter_bar.setVisible(False)
                return
            self.group_filter_bar.setVisible(True)
            self.cb_group_filter.addItem(f"全部分组 ({len(self.tasks)})", "")
            restore_idx = 0
            for idx, grp in enumerate(sorted(counts.keys()), start=1):
                self.cb_group_filter.addItem(f"{grp} ({counts[grp]})", grp)
                if grp == prev_group:
                    restore_idx = idx
            self.cb_group_filter.setCurrentIndex(restore_idx)
        finally:
            self.cb_group_filter.blockSignals(False)

    def _apply_table_filter(self):
        q = self.ed_search.text().strip().lower()
        selected_group = ""
        if hasattr(self, "cb_group_filter") and self.cb_group_filter.count() > 0:
            selected_group = str(self.cb_group_filter.currentData() or "")
        for r, t in enumerate(self.tasks):
            group_mismatch = bool(selected_group) and (t.source_group != selected_group)
            hay = f"{t.drawing_number} {t.part_name} {t.material} {t.source_group} {t.image_path}".lower()
            search_mismatch = bool(q) and (q not in hay)
            self.tbl.setRowHidden(r, group_mismatch or search_mismatch)
        self._refresh_selection_and_pipeline_counts()

    def _batch_check(self, mode: str):
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            for r, t in enumerate(self.tasks):
                if self.tbl.isRowHidden(r):
                    continue
                it = self.tbl.item(r, 0)
                if not it:
                    continue
                if mode == "all":
                    it.setCheckState(Qt.CheckState.Checked)
                elif mode == "none":
                    it.setCheckState(Qt.CheckState.Unchecked)
                elif mode == "todo":
                    is_todo = "完成" not in t.sw_status
                    it.setCheckState(Qt.CheckState.Checked if is_todo else Qt.CheckState.Unchecked)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_selection_and_pipeline_counts()

    def _get_checked_tasks(self) -> List[TaskRecord]:
        res = []
        for r, t in enumerate(self.tasks):
            if self.tbl.isRowHidden(r):
                continue
            it = self.tbl.item(r, 0)
            if it and it.checkState() == Qt.CheckState.Checked:
                res.append(t)
        return res

    def _is_task_active(self, t: TaskRecord) -> bool:
        if any(tid == t.task_id for _kind, tid in self._running_jobs):
            return True
        return any(
            any(tok in s for tok in ACTIVE_STATUS_TOKENS)
            for s in (t.analyze_status, t.sw_status, t.qa_status)
        )

    def _remove_selected_task(self):
        tid = self.current_task_id
        if not tid or tid not in self.task_map:
            rows = self.tbl.selectionModel().selectedRows()
            if not rows:
                return
            row = rows[0].row()
            if 0 <= row < len(self.tasks):
                tid = self.tasks[row].task_id
            else:
                return
        row_idx = next((r for r, x in enumerate(self.tasks) if x.task_id == tid), -1)
        if row_idx < 0 or self.tbl.isRowHidden(row_idx):
            return
        t = self.task_map[tid]
        if self._is_task_active(t):
            ans = QMessageBox.question(
                self,
                "确认移除运行中任务",
                f"任务 {t.drawing_number or tid} 当前正在执行或排队中，确定从列表移除？\n（不会删除已生成的 SolidWorks 文件）",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self.tasks = [x for x in self.tasks if x.task_id != tid]
        self.task_map.pop(tid, None)
        self._spec_valid_cache.pop(tid, None)
        self._pending_reanalyze_snapshots.pop(tid, None)
        if self.tasks:
            next_idx = min(max(0, row_idx), len(self.tasks) - 1)
            self.current_task_id = self.tasks[next_idx].task_id
        else:
            self.current_task_id = None
        self._rebuild_table()
        self._save_state()
        self.log(f"已从列表移除任务：{t.drawing_number or tid}")

    def _clear_tasks(self):
        if not self.tasks:
            return
        ans = QMessageBox.question(self, "确认清空", "确定清空当前任务列表？（不会删除已生成的 SolidWorks 文件）")
        if ans == QMessageBox.StandardButton.Yes:
            self.tasks.clear()
            self.task_map.clear()
            self._spec_valid_cache.clear()
            self._pending_reanalyze_snapshots.clear()
            self.current_task_id = None
            self._rebuild_table()
            self._save_state()

    def _show_table_context_menu(self, pos):
        row = self.tbl.rowAt(pos.y())
        if row < 0 or row >= len(self.tasks):
            return
        self.tbl.selectRow(row)
        t = self.tasks[row]

        menu = QMenu(self)
        sw_busy = self._is_sw_build_active()
        act_ai = menu.addAction("单张识图", self._run_single_analyze)
        act_ai.setEnabled(bool(t.image_path) and os.path.exists(t.image_path))
        sw_label = "单张 SW 建模出图（优先插队）" if sw_busy else "单张 SW 建模出图"
        act_sw = menu.addAction(sw_label, self._run_single_sw)
        act_sw.setEnabled(t.get_spec() is not None)
        act_qa = menu.addAction("单张视觉 QA", self._run_single_qa)
        act_qa.setEnabled(
            bool(t.preview_drw_path) and os.path.exists(t.preview_drw_path)
            and bool(t.image_path) and os.path.exists(t.image_path)
        )

        menu.addSeparator()

        part_label = "打开 .SLDPRT（当前零件建完即开）" if sw_busy else "打开 .SLDPRT"
        drw_label = "打开 .SLDDRW（当前零件建完即开）" if sw_busy else "打开 .SLDDRW"
        act_part = menu.addAction(part_label, lambda: self._open_current_sw_file("part"))
        act_part.setEnabled(bool(t.part_path) and os.path.exists(t.part_path))
        act_drw = menu.addAction(drw_label, lambda: self._open_current_sw_file("drw"))
        act_drw.setEnabled(bool(t.drawing_path) and os.path.exists(t.drawing_path))
        act_pdf = menu.addAction("打开 .pdf", self._open_current_pdf)
        act_pdf.setEnabled(bool(t.pdf_path) and os.path.exists(t.pdf_path))
        src_path = t.source_path or t.image_path
        act_src = menu.addAction("打开源文件位置", lambda: self._open_source_location(t))
        act_src.setEnabled(bool(src_path) and os.path.exists(src_path))

        menu.addSeparator()
        menu.addAction("从列表移除", self._remove_selected_task)

        menu.exec(self.tbl.viewport().mapToGlobal(pos))

    def _on_row_selected(self):
        rows = self.tbl.selectionModel().selectedRows()
        if not rows:
            self.current_task_id = None
            self._clear_task_details()
            return
        row = rows[0].row()
        if 0 <= row < len(self.tasks):
            t = self.tasks[row]
            self.current_task_id = t.task_id
            self._show_task_details(t)

    def _clear_task_details(self):
        self.viewer_orig.set_image("", 0)
        self.viewer_3d.set_image("", 0)
        self.viewer_drw.set_image("", 0)
        self.viewer_cmp_left.set_image("", 0)
        self.viewer_cmp_right.set_image("", 0)
        self.ed_spec_json.clear()
        self.ed_custom_script.clear()
        self.txt_qa_report.clear()
        self.lbl_summary.setText("未选择任务")
        for chip in self.artifact_chips.values():
            chip.setEnabled(False)
        for btn in (self.btn_one_ai, self.btn_one_sw, self.btn_one_qa):
            btn.setEnabled(False)

    def _show_task_details(self, t: TaskRecord):
        self.viewer_orig.set_image(t.image_path, t.rotation_deg)
        self.viewer_3d.set_image(t.preview_3d_path, 0)
        self.viewer_drw.set_image(t.preview_drw_path, 0)
        self.viewer_cmp_left.set_image(t.image_path, t.rotation_deg)
        self.viewer_cmp_right.set_image(t.preview_drw_path, 0)

        self.ed_spec_json.setPlainText(t.spec_json)
        self.ed_custom_script.setPlainText(t.custom_script)
        self.txt_qa_report.setPlainText(t.qa_summary or "尚未执行视觉 QA 复核。")

        spec = t.get_spec()
        cat_txt = spec.category if spec else "未识别"
        conf_txt = f"{spec.confidence * 100:.0f}%" if spec else "-"
        wt_bp = f"{t.bom_weight_kg:g} kg" if t.bom_weight_kg is not None else "-"
        wt_3d = f"{t.calculated_mass_kg:.3f} kg" if t.calculated_mass_kg is not None else "-"
        diff = f"({t.mass_diff_pct:+.1f}%)" if t.mass_diff_pct is not None else ""
        src_tag = (t.source_kind or "image").upper()
        if t.dxf_path:
            src_tag += " (矢量DXF已提取)"
        group_html = f" &nbsp;|&nbsp; <b>分组：</b>{html.escape(t.source_group)}" if t.source_group else ""
        self.lbl_summary.setText(
            f"<b>图号：</b>{html.escape(t.drawing_number or '-')} &nbsp;|&nbsp; <b>名称：</b>{html.escape(t.part_name or '-')} &nbsp;|&nbsp; <b>材料：</b>{html.escape(t.material or '-')}{group_html}<br>"
            f"<b>源文件：</b>{html.escape(src_tag)} &nbsp;|&nbsp; <b>建模类别：</b>{html.escape(cat_txt)} &nbsp;|&nbsp; <b>识图置信度：</b>{html.escape(conf_txt)}<br>"
            f"<b>重量核对：</b>蓝图 {html.escape(wt_bp)} vs 3D计算 {html.escape(wt_3d)} {html.escape(diff)}<br>"
            f"<b>备注：</b>{html.escape(t.notes or '无')}"
        )

        # Update artifact quick-open chips based on real file existence
        artifact_paths = {
            "sldprt": t.part_path,
            "step": t.step_path,
            "slddrw": t.drawing_path,
            "pdf": t.pdf_path,
            "dwg": t.dwg_path,
        }
        for key, path in artifact_paths.items():
            exists = bool(path) and os.path.exists(path)
            chip = self.artifact_chips[key]
            chip.setEnabled(exists)
            chip.setToolTip(path if exists else f"尚未生成 {key.upper()} 文件")

        for btn in (self.btn_one_ai, self.btn_one_sw, self.btn_one_qa):
            btn.setEnabled(True)

    def _on_manual_rotation(self, new_deg: int):
        if self.current_task_id and self.current_task_id in self.task_map:
            t = self.task_map[self.current_task_id]
            t.rotation_deg = new_deg
            self.viewer_cmp_left.set_image(t.image_path, new_deg)
            self._save_state()

    def _update_stats(self):
        total = len(self.tasks)
        ai_done = sum(1 for t in self.tasks if "完成" in t.analyze_status or "已核对" in t.analyze_status)
        sw_done = sum(1 for t in self.tasks if "完成" in t.sw_status)
        qa_pass = sum(1 for t in self.tasks if "通过" in t.qa_status)
        self.lbl_stats.setText(f"总计 {total} | 识图 {ai_done} | SW {sw_done} | QA {qa_pass}")
        self._refresh_selection_and_pipeline_counts()
        if not self._running_jobs:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            self.progress_bar.setFormat(f"SW 总体完成进度: {sw_done}/{total} (%p%)")
            self.progress_bar.setValue(int(sw_done / total * 100) if total else 0)

    # ------------------------------------------------------------------
    # Editing Spec JSON / Custom Script
    # ------------------------------------------------------------------
    def _apply_edited_spec(self):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        raw = self.ed_spec_json.toPlainText().strip()
        try:
            spec = BlueprintSpec.model_validate_json(raw)
        except Exception as e:
            QMessageBox.warning(self, "JSON 格式或字段校验失败", str(e))
            return
        t.spec_json = spec.model_dump_json(indent=2)
        t.drawing_number = spec.drawing_number
        t.part_name = spec.part_name
        t.material = spec.material
        if spec.blueprint_weight_kg is not None:
            t.bom_weight_kg = spec.blueprint_weight_kg
        val = validate_blueprint_spec(spec)
        t.calculated_mass_kg = val.estimated_mass_kg
        t.mass_diff_pct = val.mass_diff_pct
        t.analyze_status = "已核对" if val.ok else "待复核(警告)"
        t.notes = "；".join(val.warnings) if val.warnings else "参数校验通过"
        self._refresh_task_row(t.task_id)
        self.log(f"[{t.drawing_number}] 已应用人工编辑的规格 JSON，理论质量={val.estimated_mass_kg} kg。")

    def _apply_edited_script(self):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        t.custom_script = self.ed_custom_script.toPlainText()
        self._save_state()
        self.log(f"[{t.drawing_number}] 已保存自定义 SolidWorks 脚本修改。")

    # ------------------------------------------------------------------
    # Concurrent Blueprint Analysis & Visual QA (Antigravity Bridge / CLI / Gemini API)
    # ------------------------------------------------------------------
    def _check_engine_ready(self, *, interactive: bool = True) -> bool:
        if self.cfg.ai_engine == "antigravity_bridge":
            return True
        if self.cfg.ai_engine == "antigravity_cli":
            ok, msg = AntigravityCLIAgent(self.cfg).is_available()
            if not ok and interactive:
                QMessageBox.warning(self, "未检测到 Antigravity CLI (agy)", msg)
            return ok
        # gemini_api
        if not self.cfg.resolve_api_key():
            if not interactive:
                return False
            ans = QMessageBox.question(
                self, "缺少 Gemini API Key",
                "当前引擎为【Gemini API Key】但尚未填写 Key。\n点击【Yes】打开设置（也可直接在顶部切换到【Antigravity 桥接】复用订阅额度）。",
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._open_settings()
            return bool(self.cfg.resolve_api_key())
        return True

    def _dispatch_analyze(self, task_list: List[TaskRecord]):
        self._quota_breaker_tripped = False
        valid = [t for t in task_list if t.image_path and os.path.exists(t.image_path)]
        if not valid:
            QMessageBox.information(self, "提示", "请先勾选包含有效扫描蓝图图片的任务。")
            return
        if not self._check_engine_ready():
            return

        row_by_id = {t.task_id: r for r, t in enumerate(self.tasks)}

        # Mode 1: Antigravity Subscription File-Bridge (Parallel Subagents + Live Reload)
        if self.cfg.ai_engine == "antigravity_bridge":
            batch_path, prompt = AntigravityBridgeManager.export_pending_analyze_batch(
                valid, self.bom_data, self.cfg.output_dir, max_parallel=self.cfg.max_gemini_workers
            )
            for t in valid:
                t.analyze_status = "等待AGY并发..."
                r = row_by_id.get(t.task_id)
                if r is not None:
                    self._populate_row(r, t, keep_checked=True)
            if self.current_task_id and self.current_task_id in self.task_map:
                self._show_task_details(self.task_map[self.current_task_id])
            self._update_stats()
            self._refresh_stop_button_state()
            self._save_state()
            QApplication.clipboard().setText(prompt)
            self.log(f"已导出 {len(valid)} 项待识图批次到 {batch_path}，并自动复制 Antigravity 并发指令到剪贴板！")
            dlg = AntigravityBridgeDialog(
                "Antigravity 订阅并发识图（实时监听已开启）",
                batch_path,
                prompt,
                len(valid),
                self.cfg,
                self,
                palette=self._theme_palette,
            )
            dlg.exec()
            return

        # Mode 2 & 3: Concurrent QThreadPool (Antigravity CLI `agy` OR Gemini API Key)
        AntigravityCLIAgent.reset_cancel()
        batch_cancel = threading.Event()
        self._batch_cancel_events.append(batch_cancel)
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
        for t in valid:
            t.analyze_status = "排队中"
            r = row_by_id.get(t.task_id)
            if r is not None:
                self._populate_row(r, t, keep_checked=True)
            bom_hint = self.bom_data.get(normalize_drawing_no(t.drawing_number))
            runnable = GeminiAnalyzeRunnable(
                dataclasses.replace(self.cfg),
                t.model_copy(deep=True),
                bom_hint=bom_hint,
                cancel_event=batch_cancel,
            )
            runnable.signals.started.connect(self._on_ai_started)
            runnable.signals.progress.connect(self._on_ai_progress)
            runnable.signals.spec_ready.connect(self._on_ai_spec_ready)
            runnable.signals.finished.connect(
                lambda tid, sj, rot, val, scr, _r=runnable: self._handle_ai_finished(_r, tid, sj, rot, val, scr)
            )
            runnable.signals.failed.connect(
                lambda tid, err, _r=runnable: self._handle_ai_failed(_r, tid, err)
            )
            runnable.signals.settled.connect(lambda _r=runnable: self._release_runnable(_r))
            runnable.setAutoDelete(False)
            self._active_runnables.append(runnable)
            self.thread_pool.start(runnable)
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._update_stats()
        self._refresh_stop_button_state()
        self._save_state()
        self.log(f"已派发 {len(valid)} 项并发识图任务（引擎={AI_ENGINES.get(self.cfg.ai_engine)}，并发={self.cfg.max_gemini_workers}）。")

    def _run_batch_analyze(self):
        checked = self._get_checked_tasks()
        valid = [t for t in checked if t.image_path and os.path.exists(t.image_path)]
        if not valid:
            self._dispatch_analyze(checked)
            return
        done = [t for t in valid if is_task_analyzed_complete(t)]
        todo = [t for t in valid if not is_task_analyzed_complete(t)]
        if done and todo:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("发现已完成识图项")
            box.setText(
                f"已勾选 {len(valid)} 项，其中 {len(done)} 项已完成识图、{len(todo)} 项尚未完成。"
            )
            btn_todo = box.addButton(f"仅识别未完成 ({len(todo)})", QMessageBox.ButtonRole.AcceptRole)
            btn_all = box.addButton(f"全部重新识图 ({len(valid)})", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_todo)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_todo:
                self._dispatch_analyze(todo)
            elif clicked == btn_all:
                self._dispatch_analyze(valid)
            return
        if done and not todo:
            ans = QMessageBox.question(
                self,
                "重新识图确认",
                f"已勾选的 {len(done)} 项均已完成识图，是否全部重新识图？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._dispatch_analyze(valid)
            return
        self._dispatch_analyze(valid)

    def _run_single_analyze(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_analyze([self.task_map[self.current_task_id]])

    def _release_runnable(self, runnable):
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)

    def _handle_ai_finished(self, runnable, tid: str, spec_json: str, applied_rot: int, val: ValidationResult, custom_script: str):
        self._release_runnable(runnable)
        self._clear_job_running("ai", tid)
        self._on_ai_finished(tid, spec_json, applied_rot, val, custom_script)

    def _handle_ai_failed(self, runnable, tid: str, err: str):
        self._release_runnable(runnable)
        self._clear_job_running("ai", tid)
        self._on_ai_failed(tid, err)

    def _on_ai_started(self, tid: str):
        if self._closing or not shiboken6.isValid(self):
            return
        if tid in self.task_map:
            t = self.task_map[tid]
            t.analyze_status = "识图中..."
            self._refresh_task_row(tid)
            self._set_job_running("ai", tid, "AI读取蓝图尺寸中...", reset_start=True)
            self.log(f"[{t.drawing_number}] 开始识图（单张约 20–40s，异形件自动追加脚本生成）...")

    def _on_ai_progress(self, tid: str, stage: str):
        if self._closing or not shiboken6.isValid(self):
            return
        if tid in self.task_map:
            t = self.task_map[tid]
            self._set_job_running("ai", tid, stage, reset_start=False)
            self.log(f"[{t.drawing_number}] {stage}")

    _SNAPSHOT_FIELDS: Tuple[str, ...] = (
        "spec_json",
        "custom_script",
        "notes",
        "drawing_number",
        "part_name",
        "material",
        "bom_weight_kg",
        "calculated_mass_kg",
        "mass_diff_pct",
        "rotation_deg",
        "analyze_status",
    )

    def _snapshot_task_if_recoverable(self, task: TaskRecord) -> None:
        if (
            task.task_id not in self._pending_reanalyze_snapshots
            and _has_recoverable_completed_spec(task)
        ):
            self._pending_reanalyze_snapshots[task.task_id] = {
                field: getattr(task, field) for field in self._SNAPSHOT_FIELDS
            }

    def _rollback_reanalyze_snapshot(self, task: TaskRecord) -> bool:
        snap = self._pending_reanalyze_snapshots.pop(task.task_id, None)
        if snap is None:
            return False
        for field, value in snap.items():
            setattr(task, field, value)
        if not ("完成" in task.analyze_status or "已核对" in task.analyze_status):
            _restore_prior_complete_status_if_valid(task)
        return True

    def _on_ai_spec_ready(self, tid: str, spec_json: str, applied_rot: int, val: ValidationResult):
        """Immediately populate recognized dimensions when Step 1 finishes before custom_script Step 2."""
        if self._closing or not shiboken6.isValid(self):
            return
        t = self.task_map.get(tid)
        if not t:
            return
        self._snapshot_task_if_recoverable(t)
        spec = BlueprintSpec.model_validate_json(spec_json)
        t.spec_json = spec_json
        t.rotation_deg = applied_rot
        t.drawing_number = spec.drawing_number or t.drawing_number
        t.part_name = spec.part_name or t.part_name
        t.material = spec.material or t.material
        if spec.blueprint_weight_kg is not None:
            t.bom_weight_kg = spec.blueprint_weight_kg
        t.calculated_mass_kg = val.estimated_mass_kg
        t.mass_diff_pct = val.mass_diff_pct
        t.analyze_status = "生成脚本中..."
        t.notes = f"尺寸已识别({spec.category})，正在生成 SolidWorks 异形件脚本..."
        self._refresh_task_row(tid)
        self._set_job_running("ai", tid, "生成异形件SW脚本中...", reset_start=False)
        self.log(f"[{t.drawing_number}] 蓝图尺寸识别完成 ({t.part_name}, {t.material})，正在自动生成异形件 SW 建模脚本...")

    def _on_ai_finished(self, tid: str, spec_json: str, applied_rot: int, val: ValidationResult, custom_script: str):
        if self._closing or not shiboken6.isValid(self):
            return
        t = self.task_map.get(tid)
        if not t:
            return
        self._pending_reanalyze_snapshots.pop(tid, None)
        spec = BlueprintSpec.model_validate_json(spec_json)
        t.spec_json = spec_json
        t.rotation_deg = applied_rot
        t.drawing_number = spec.drawing_number or t.drawing_number
        t.part_name = spec.part_name or t.part_name
        t.material = spec.material or t.material
        if spec.blueprint_weight_kg is not None:
            t.bom_weight_kg = spec.blueprint_weight_kg
        if custom_script:
            t.custom_script = custom_script
        t.calculated_mass_kg = val.estimated_mass_kg
        t.mass_diff_pct = val.mass_diff_pct
        status, notes, val = _classify_analyzed_spec(spec, val=val)
        t.analyze_status = status
        t.notes = notes
        self._refresh_task_row(tid)
        self.log(f"[识图完成] {t.drawing_number} {t.part_name} | 类别={spec.category} | 理论重={val.estimated_mass_kg}kg")

        if self.cfg.auto_build_sw_after_analyze:
            self._dispatch_sw([t])

    def _on_ai_failed(self, tid: str, err: str):
        if self._closing or not shiboken6.isValid(self):
            return
        t = self.task_map.get(tid)
        if not t:
            return
        if is_quota_exhausted_error(err):
            rolled_back = self._rollback_reanalyze_snapshot(t)
            if rolled_back or _restore_prior_complete_status_if_valid(t):
                self._refresh_task_row(tid)
                self.log(f"[配额上限] {t.drawing_number} 配额不足，已保留既有识图结果")
            else:
                t.analyze_status = "失败"
                t.notes = err.splitlines()[0][:160]
                self._refresh_task_row(tid)
                self.log(f"[识图失败] {t.drawing_number}: {err}")
            if not self._quota_breaker_tripped:
                self._quota_breaker_tripped = True
                self._stop_queues(
                    reason="检测到订阅配额已达上限，已自动暂停剩余任务（请切换模型或等待配额重置）"
                )
            return
        self._pending_reanalyze_snapshots.pop(tid, None)
        t.analyze_status = "失败"
        t.notes = err.splitlines()[0][:160]
        self._refresh_task_row(tid)
        self.log(f"[识图失败] {t.drawing_number}: {err}")

    # ---- Visual QA ----
    def _dispatch_qa(self, task_list: List[TaskRecord], *, interactive: bool = True):
        self._quota_breaker_tripped = False
        ready = [t for t in task_list if t.preview_drw_path and os.path.exists(t.preview_drw_path) and t.image_path and os.path.exists(t.image_path)]
        if not ready:
            if interactive:
                QMessageBox.information(self, "提示", "请先完成 SolidWorks 出图后再执行视觉 QA。")
            return
        if not self._check_engine_ready(interactive=interactive):
            return

        row_by_id = {t.task_id: r for r, t in enumerate(self.tasks)}

        if self.cfg.ai_engine == "antigravity_bridge":
            batch_path, prompt = AntigravityBridgeManager.export_pending_qa_batch(
                ready, self.cfg.output_dir, max_parallel=self.cfg.max_gemini_workers
            )
            for t in ready:
                t.qa_status = "等待AGY质检..."
                r = row_by_id.get(t.task_id)
                if r is not None:
                    self._populate_row(r, t, keep_checked=True)
            if self.current_task_id and self.current_task_id in self.task_map:
                self._show_task_details(self.task_map[self.current_task_id])
            self._update_stats()
            self._refresh_stop_button_state()
            self._save_state()
            QApplication.clipboard().setText(prompt)
            self.log(f"已导出 {len(ready)} 项视觉 QA 到 {batch_path}，并自动复制指令到剪贴板！")
            if interactive:
                dlg = AntigravityBridgeDialog(
                    "Antigravity 订阅并发视觉 QA（实时监听已开启）",
                    batch_path,
                    prompt,
                    len(ready),
                    self.cfg,
                    self,
                    palette=self._theme_palette,
                )
                dlg.exec()
            return

        AntigravityCLIAgent.reset_cancel()
        batch_cancel = threading.Event()
        self._batch_cancel_events.append(batch_cancel)
        for t in ready:
            t.qa_status = "质检中..."
            r = row_by_id.get(t.task_id)
            if r is not None:
                self._populate_row(r, t, keep_checked=True)
            self._set_job_running("qa", t.task_id, "AI视觉对比质检中...", reset_start=True)
            runnable = GeminiQARunnable(
                dataclasses.replace(self.cfg),
                t.model_copy(deep=True),
                cancel_event=batch_cancel,
            )
            runnable.signals.progress.connect(lambda tid, msg: self._set_job_running("qa", tid, msg))
            runnable.signals.finished.connect(lambda tid, rep, _r=runnable: self._handle_qa_finished(_r, tid, rep))
            runnable.signals.failed.connect(lambda tid, err, _r=runnable: self._handle_qa_failed(_r, tid, err))
            runnable.signals.settled.connect(lambda _r=runnable: self._release_runnable(_r))
            runnable.setAutoDelete(False)
            self._active_runnables.append(runnable)
            self.thread_pool.start(runnable)
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._update_stats()
        self._refresh_stop_button_state()
        self._save_state()
        self.log(f"已派发 {len(ready)} 项并发视觉质检 QA 任务。")

    def _handle_qa_finished(self, runnable, tid: str, report: QAReport):
        self._release_runnable(runnable)
        self._clear_job_running("qa", tid)
        self._on_qa_finished(tid, report)

    def _handle_qa_failed(self, runnable, tid: str, err: str):
        self._release_runnable(runnable)
        self._clear_job_running("qa", tid)
        self._on_qa_failed(tid, err)

    def _run_batch_qa(self):
        self._dispatch_qa(self._get_checked_tasks())

    def _run_single_qa(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_qa([self.task_map[self.current_task_id]])

    def _on_qa_finished(self, tid: str, report: QAReport):
        if self._closing or not shiboken6.isValid(self):
            return
        t = self.task_map.get(tid)
        if not t:
            return
        t.qa_score = report.score
        t.qa_status = f"通过({report.score})" if report.passed else f"未通过({report.score})"
        lines = [f"评分：{report.score}/100 | 结论：{'通过' if report.passed else '需修改'}", f"摘要：{report.summary}"]
        for iss in report.issues:
            lines.append(f"- [{iss.severity.upper()}] {iss.description}" + (f" -> 建议：{iss.suggested_fix}" if iss.suggested_fix else ""))
        t.qa_summary = "\n".join(lines)
        self._refresh_task_row(tid)
        self.log(f"[视觉QA] {t.drawing_number}: {t.qa_status} | {report.summary}")

    def _on_qa_failed(self, tid: str, err: str):
        if self._closing or not shiboken6.isValid(self):
            return
        t = self.task_map.get(tid)
        if not t:
            return
        t.qa_status = "QA失败"
        t.qa_summary = err
        self._refresh_task_row(tid)
        self.log(f"[视觉QA失败] {t.drawing_number}: {err}")
        if is_quota_exhausted_error(err) and not self._quota_breaker_tripped:
            self._quota_breaker_tripped = True
            self._stop_queues(reason="检测到订阅配额已达上限，已自动暂停剩余质检任务")

    # ------------------------------------------------------------------
    # SolidWorks Single-Queue Execution
    # ------------------------------------------------------------------
    def _is_sw_build_active(self) -> bool:
        return (
            callable(getattr(self.sw_worker, "is_busy_with_builds", None))
            and bool(self.sw_worker.is_busy_with_builds())
        ) or any(kind == "sw" for kind, _ in self._running_jobs)

    def _dispatch_sw(self, task_list: List[TaskRecord], *, high_priority: bool = False):
        ready = [t for t in task_list if t.get_spec() is not None]
        if not ready:
            QMessageBox.information(self, "提示", "选中项尚无结构化参数 JSON。请先执行【1. 识图】或点击【示例样板】。")
            return
        if not high_priority:
            to_queue = [t for t in ready if t.sw_status != "建模中..."]
            if not to_queue:
                self.log("选中零件正在 SolidWorks 中建模，无需重复入队。")
                return
        else:
            to_queue = ready
        sw_busy_before = self._is_sw_build_active()
        active_tid = (
            self.sw_worker.active_build_task_id()
            if callable(getattr(self.sw_worker, "active_build_task_id", None))
            else None
        )
        added_count = 0
        refreshed_count = 0
        rejected_count = 0
        first_queued: Optional[bool] = None
        first_was_pending = False
        row_by_id = {t.task_id: r for r, t in enumerate(self.tasks)}
        any_row_updated = False
        for t in to_queue:
            was_pending = t.sw_status == "排队中"
            if high_priority:
                queued = self.sw_worker.enqueue_build(t, high_priority=True)
            else:
                queued = self.sw_worker.enqueue_build(t)
            if first_queued is None:
                first_queued = queued
                first_was_pending = was_pending
            if queued is False:
                if was_pending:
                    refreshed_count += 1
                else:
                    rejected_count += 1
                continue
            added_count += 1
            if t.sw_status != "建模中...":
                t.sw_status = "排队中"
                r = row_by_id.get(t.task_id)
                if r is not None:
                    self._populate_row(r, t, keep_checked=True)
                any_row_updated = True

        if any_row_updated:
            if self.current_task_id and self.current_task_id in self.task_map:
                self._show_task_details(self.task_map[self.current_task_id])
            self._update_stats()
            self._refresh_stop_button_state()
            self._save_state()

        if high_priority:
            t0 = to_queue[0]
            stopping = (
                callable(getattr(self.sw_worker, "is_stopping", None))
                and bool(self.sw_worker.is_stopping())
            )
            if first_queued is False:
                if stopping:
                    self.log(f"SolidWorks 队列不可用（可能正在关闭），未能加入任务 {t0.drawing_number}。")
                elif first_was_pending:
                    self.log(f"单张任务 {t0.drawing_number} 已在建模队列中，已刷新参数并优先置顶。")
                elif active_tid and t0.task_id == active_tid:
                    self.log(f"该零件 {t0.drawing_number} 正在建模中且已排队一次高优先级重算，已刷新待重跑参数。")
                else:
                    self.log(f"SolidWorks 队列不可用（可能正在关闭），未能加入任务 {t0.drawing_number}。")
            elif active_tid and t0.task_id == active_tid:
                self.log(f"该零件 {t0.drawing_number} 正在建模中，已追加一次高优先级重算（当前构建结束后立即重跑）。")
            elif sw_busy_before:
                self.log(f"已将单张任务 {t0.drawing_number} 插入高优先级 SolidWorks 建模队列（将在当前零件完成后优先构建）。")
            else:
                self.log("已将 1 项零件加入 SolidWorks 建模队列，开始依次自动建模与出图...")
        else:
            if added_count > 0 and refreshed_count > 0:
                self.log(f"已将 {added_count} 项零件加入 SolidWorks 建模队列（另刷新 {refreshed_count} 项已在排队任务）。")
            elif added_count > 0:
                self.log(f"已将 {added_count} 项零件加入 SolidWorks 建模队列，开始依次自动建模与出图...")
            elif refreshed_count > 0:
                self.log(f"选中的 {refreshed_count} 项零件已在 SolidWorks 建模队列中，已刷新参数。")
            elif rejected_count > 0:
                self.log("SolidWorks 队列不可用（可能正在关闭），未能加入选中任务。")

    def _run_batch_sw(self):
        checked = self._get_checked_tasks()
        ready = [t for t in checked if t.get_spec() is not None]
        if not ready:
            self._dispatch_sw(checked)
            return
        done = [t for t in ready if is_task_sw_complete(t)]
        todo = [t for t in ready if not is_task_sw_complete(t)]
        if done and todo:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("发现已完成建模项")
            box.setText(
                f"已勾选 {len(ready)} 项，其中 {len(done)} 项已完成建模、{len(todo)} 项尚未完成。"
            )
            btn_todo = box.addButton(f"仅建模未完成 ({len(todo)})", QMessageBox.ButtonRole.AcceptRole)
            btn_all = box.addButton(f"全部重新建模 ({len(ready)})", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_todo)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_todo:
                self._dispatch_sw(todo)
            elif clicked == btn_all:
                self._dispatch_sw(ready)
            return
        if done and not todo:
            ans = QMessageBox.question(
                self,
                "重新建模确认",
                f"已勾选的 {len(done)} 项均已完成建模，是否全部重新建模？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._dispatch_sw(ready)
            return
        self._dispatch_sw(ready)

    def _run_single_sw(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_sw([self.task_map[self.current_task_id]], high_priority=True)

    def _update_sw_status_tooltip(self):
        if self.cfg.sw_headless_mode:
            policy_label = SW_LAUNCH_POLICIES.get(self.cfg.sw_launch_policy, self.cfg.sw_launch_policy)
            self.btn_sw_status.setToolTip(
                f"SolidWorks 无头静默模式已启用（策略：{policy_label}）\n"
                "点击重新检测并连接 SolidWorks"
            )
        else:
            self.btn_sw_status.setToolTip("点击重新检测并连接 SolidWorks")

    def _on_sw_connection_changed(self, ok: bool, msg: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._sw_state = ok
        display_msg = f"{msg} [无头]" if (self.cfg.sw_headless_mode and "无头" not in msg) else msg
        self.btn_sw_status.setText(display_msg)
        self._update_sw_status_tooltip()
        dot_color = self._theme_palette.sw_ok if ok else self._theme_palette.sw_err
        self.btn_sw_status.setIcon(make_icon("dot", dot_color, size=14))
        self.btn_sw_status.setProperty("swState", "ok" if ok else "err")
        self.btn_sw_status.style().unpolish(self.btn_sw_status)
        self.btn_sw_status.style().polish(self.btn_sw_status)
        self.log(display_msg)

    def _on_sw_started(self, tid: str):
        if self._closing or not shiboken6.isValid(self):
            return
        if tid in self.task_map:
            self.task_map[tid].sw_status = "建模中..."
            self._refresh_task_row(tid)
            self._set_job_running("sw", tid, "SW建模与出图中...", reset_start=True)

    def _on_sw_log(self, tid: str, msg: str):
        if self._closing or not shiboken6.isValid(self):
            return
        prefix = f"[{self.task_map[tid].drawing_number}] " if tid in self.task_map else ""
        self.log(prefix + msg)
        if tid and ("sw", tid) in self._running_jobs:
            self._set_job_running("sw", tid, msg[:18])

    def _on_sw_finished(self, tid: str, out: BuildOutput, final_script: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._clear_job_running("sw", tid)
        t = self.task_map.get(tid)
        if not t:
            return
        t.sw_status = "完成"
        t.part_path = out.part_path
        t.step_path = out.step_path
        t.drawing_path = out.drawing_path
        t.pdf_path = out.pdf_path
        t.dwg_path = out.dwg_path
        t.preview_3d_path = out.preview_3d_path
        t.preview_drw_path = out.preview_drw_path
        t.calculated_mass_kg = out.calculated_mass_kg
        if final_script:
            t.custom_script = final_script
        if t.bom_weight_kg and t.bom_weight_kg > 0:
            t.mass_diff_pct = round((out.calculated_mass_kg - t.bom_weight_kg) / t.bom_weight_kg * 100.0, 1)
        t.notes = f"特征: {', '.join(out.features)}"
        self._refresh_task_row(tid)
        exported_labels = [
            lbl for lbl, p in (
                (".SLDPRT", out.part_path),
                (".STEP", out.step_path),
                (".SLDDRW", out.drawing_path),
                (".pdf", out.pdf_path),
                (".dwg", out.dwg_path),
            ) if p
        ]
        self.log(f"[SW完成] {t.drawing_number} {t.part_name} -> {' / '.join(exported_labels)} (实际3D重 {out.calculated_mass_kg:.3f} kg)")

        if self.cfg.export_progress_xlsx:
            try:
                xlsx = str(Path(self.cfg.output_dir) / "建模与出图进度表.xlsx")
                export_progress_excel(self.tasks, xlsx)
            except Exception:
                pass

        if self.cfg.auto_qa_after_sw and self.cfg.ai_engine != "antigravity_bridge" and t.image_path:
            if not (t.preview_drw_path and os.path.exists(t.preview_drw_path)):
                self.log(f"[视觉QA跳过] {t.drawing_number}: 未生成工程图预览 PNG，已跳过自动视觉 QA。")
            elif self._check_engine_ready(interactive=False):
                self._dispatch_qa([t], interactive=False)

    def _on_sw_failed(self, tid: str, err: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._clear_job_running("sw", tid)
        t = self.task_map.get(tid)
        if not t:
            return
        t.sw_status = "失败"
        t.notes = err[:180]
        self._refresh_task_row(tid)
        self.log(f"[SW失败] {t.drawing_number}: {err}")

    def _stop_queues(self, reason: Optional[str] = None):
        self._pending_import_batches.clear()
        if self._import_worker is not None:
            self._import_worker.cancel()
        self.sw_worker.clear_pending_builds()
        for ev in self._batch_cancel_events:
            ev.set()
        self._batch_cancel_events.clear()
        for r in list(self._active_runnables):
            if not shiboken6.isValid(r):
                self._release_runnable(r)
                continue
            try:
                if self.thread_pool.tryTake(r):
                    self._release_runnable(r)
            except RuntimeError:
                self._release_runnable(r)
        self.thread_pool.clear()
        AntigravityCLIAgent.cancel_all_running()
        active_sw_tid = (
            self.sw_worker.active_build_task_id()
            if callable(getattr(self.sw_worker, "active_build_task_id", None))
            else None
        )
        self._running_jobs = {
            k: v
            for k, v in self._running_jobs.items()
            if k[0] == "sw" and active_sw_tid and k[1] == active_sw_tid
        }
        for t in self.tasks:
            if any(k in t.analyze_status for k in ("排队", "识图中", "生成脚本", "等待AGY")):
                if not self._rollback_reanalyze_snapshot(t):
                    if not _restore_prior_complete_status_if_valid(t):
                        t.analyze_status = "待识图"
            if t.sw_status == "排队中":
                t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
            if any(k in t.qa_status for k in ("质检中", "等待AGY")):
                t.qa_status = "未质检"
        self._rebuild_table()
        self._tick_running_progress()
        if reason:
            self.log(reason)
        elif active_sw_tid:
            self.log("已终止在途并发识图子进程并清空排队队列（当前 SolidWorks 正在建模的零件将在完成后正常结束）。")
        else:
            self.log("已终止在途并发识图子进程并清空排队队列。")

    # ------------------------------------------------------------------
    # External File Actions, Excel Export & Settings
    # ------------------------------------------------------------------
    def _open_current_artifact(self, kind: str):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        if kind == "sldprt":
            self._open_current_sw_file("part")
            return
        if kind == "slddrw":
            self._open_current_sw_file("drw")
            return
        t = self.task_map[self.current_task_id]
        path_map = {"step": t.step_path, "pdf": t.pdf_path, "dwg": t.dwg_path}
        path = path_map.get(kind, "")
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "提示", f"尚未生成 {kind.upper()} 文件。")
            return
        self._open_path_external(path, kind.upper())

    def _open_source_location(self, t: TaskRecord):
        src = t.source_path or t.image_path
        if not src or not os.path.exists(src):
            QMessageBox.information(self, "提示", "源文件不存在。")
            return
        self._open_path_external(str(Path(src).parent), "源文件目录")

    def _open_current_sw_file(self, kind: str):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        path = t.part_path if kind == "part" else t.drawing_path
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "提示", "尚未生成对应的 SolidWorks 文件。")
            return
        is_actively_building = (
            callable(getattr(self.sw_worker, "is_building", None))
            and bool(self.sw_worker.is_building())
        ) or any(k == "sw" for k, _ in self._running_jobs)
        pending_builds = (
            self.sw_worker.pending_build_count()
            if callable(getattr(self.sw_worker, "pending_build_count", None))
            else 0
        )
        queued = self.sw_worker.enqueue_open_file(path)
        if queued is False:
            self.log(f"该文件已在优先打开队列中，等待当前建模步骤完成后打开: {path}")
        elif is_actively_building:
            if pending_builds > 0:
                self.log(f"已插入高优先级打开队列（跳过后续 {pending_builds} 个排队零件），等待当前零件建模完成后立即在 SolidWorks 中打开: {path}")
            else:
                self.log(f"已插入高优先级打开队列，等待当前零件建模完成后立即在 SolidWorks 中打开: {path}")
        else:
            self.log(f"正在 SolidWorks 中打开: {path}")

    def _open_current_pdf(self):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        if not t.pdf_path or not os.path.exists(t.pdf_path):
            QMessageBox.information(self, "提示", "尚未生成 PDF 工程图。")
            return
        self._open_path_external(t.pdf_path, "PDF")

    def _open_output_folder(self):
        Path(self.cfg.output_dir).mkdir(parents=True, exist_ok=True)
        self._open_path_external(self.cfg.output_dir, "输出文件夹")

    def _export_excel(self):
        if not self.tasks:
            QMessageBox.information(self, "提示", "任务列表为空。")
            return
        default_path = str(Path(self.cfg.output_dir) / "建模与出图进度表.xlsx")
        save_path, _ = QFileDialog.getSaveFileName(self, "保存进度表 Excel", default_path, "Excel (*.xlsx)")
        if not save_path:
            return
        try:
            export_progress_excel(self.tasks, save_path)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))
            return
        self.log(f"已导出进度表 Excel: {save_path}")
        ans = QMessageBox.question(self, "导出成功", f"进度表已保存至：\n{save_path}\n\n是否立即打开查看？")
        if ans == QMessageBox.StandardButton.Yes:
            self._open_path_external(save_path, "进度表 Excel")

    def _open_settings(self, tab_index: int = 0):
        old_theme = self.cfg.theme
        old_sw_headless = self.cfg.sw_headless_mode
        old_sw_policy = self.cfg.sw_launch_policy
        cfg_copy = dataclasses.replace(self.cfg)
        dlg = SettingsDialog(cfg_copy, self, palette=self._theme_palette)
        if 0 <= tab_index < dlg.tabs.count():
            dlg.tabs.setCurrentIndex(tab_index)
        if dlg.exec():
            self.cfg = cfg_copy
            self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
            self.sw_worker.update_config(dataclasses.replace(self.cfg))
            self.cb_engine_bar.blockSignals(True)
            idx = self._engine_keys.index(self.cfg.ai_engine) if self.cfg.ai_engine in self._engine_keys else 0
            self.cb_engine_bar.setCurrentIndex(idx)
            self.cb_engine_bar.blockSignals(False)
            self.chk_auto_chain.blockSignals(True)
            self.chk_auto_chain.setChecked(self.cfg.auto_build_sw_after_analyze)
            self.chk_auto_chain.blockSignals(False)
            self._sync_bridge_timer()
            self._refresh_engine_label()
            self._update_sw_status_tooltip()
            if self.cfg.theme != old_theme:
                self._apply_theme(self.cfg.theme, save=False)
            if (
                self.cfg.sw_headless_mode != old_sw_headless
                or self.cfg.sw_launch_policy != old_sw_policy
            ):
                self.sw_worker.enqueue_check_connection()
                self.log(
                    f"SolidWorks 模式已更新（无头={'开' if self.cfg.sw_headless_mode else '关'}，"
                    f"策略={self.cfg.sw_launch_policy}），正在重新连接检测..."
                )
            self.log("设置已保存生效。")

    def _check_for_updates(self, silent: bool = False):
        if self._latest_update_info is not None and not silent:
            self._open_update_dialog(self._latest_update_info)
            return
        if self._update_thread is not None and self._update_thread.isRunning():
            return
        if not silent:
            self.btn_version.setText(f"v{APP_VERSION} · 检查中...")
            self.log("正在连接 GitHub Releases 检查新版本...")
        self._update_thread = UpdateCheckThread(http_proxy=self.cfg.http_proxy, parent=self)
        self._update_thread.result_ready.connect(
            lambda has_upd, info, msg, _s=silent: self._on_update_check_done(has_upd, info, msg, _s)
        )
        self._update_thread.start()

    def _on_update_check_done(self, has_upd: bool, info: Optional[UpdateInfo], msg: str, silent: bool):
        if self._closing or not shiboken6.isValid(self):
            return
        if has_upd and info is not None:
            self._latest_update_info = info
            self.btn_version.setText(f"新版本 {info.tag_name}")
            self.btn_version.setIcon(make_icon("download", "#ffffff", disabled_color=self._theme_palette.text_disabled, size=14))
            self.btn_version.setProperty("hasUpdate", "true")
            self.btn_version.style().unpolish(self.btn_version)
            self.btn_version.style().polish(self.btn_version)
            self.log(f"[自动更新] {msg}")
            self._open_update_dialog(info)
        else:
            self.btn_version.setText(f"v{APP_VERSION}")
            self.btn_version.setIcon(QIcon())
            self.btn_version.setProperty("hasUpdate", "false")
            self.btn_version.style().unpolish(self.btn_version)
            self.btn_version.style().polish(self.btn_version)
            if not silent:
                self.log(f"[版本检查] {msg}")
                QMessageBox.information(self, "版本检查", msg)

    def _open_update_dialog(self, info: UpdateInfo):
        dlg = UpdateDialog(info, http_proxy=self.cfg.http_proxy, parent=self, palette=self._theme_palette)
        dlg.restart_requested.connect(self._shutdown_for_update)
        dlg.exec()

    def _shutdown_for_update(self):
        self.log("正在退出以应用最新版本更新...")
        self.close()
        QApplication.quit()

    def closeEvent(self, event):
        self._closing = True
        self.bridge_timer.stop()
        self.activity_timer.stop()
        self._pending_import_batches.clear()
        if self._import_worker is not None:
            worker = self._import_worker
            self._import_worker = None
            if not worker.shutdown(3000):
                _retire_qthread(worker)
        if self._update_thread is not None:
            upd_thread = self._update_thread
            self._update_thread = None
            if upd_thread.isRunning():
                if not upd_thread.wait(1500):
                    _retire_qthread(upd_thread)
        for ev in self._batch_cancel_events:
            ev.set()
        self._batch_cancel_events.clear()
        self.thread_pool.clear()
        AntigravityCLIAgent.cancel_all_running()
        if self.thread_pool.waitForDone(3000):
            self._active_runnables.clear()
        self._save_state()
        sw_shutdown = self.sw_worker.shutdown
        if len(inspect.signature(sw_shutdown).parameters) >= 1:
            sw_stopped = sw_shutdown(4000)
        else:
            sw_stopped = sw_shutdown()
        if sw_stopped is False:
            _retire_qthread(self.sw_worker)
        super().closeEvent(event)
