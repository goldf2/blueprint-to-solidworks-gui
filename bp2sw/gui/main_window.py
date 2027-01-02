"""Main PySide6 desktop GUI window for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import dataclasses
import datetime
import html
import inspect
import json
import logging
import math
import os
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Set, Tuple

if TYPE_CHECKING:
    from mfg_quote.gui.main_window import MainWindow as MfgQuoteMainWindow
    from mfg_quote.models import ProjectAnalysisResult

logger = logging.getLogger(__name__)

import shiboken6
from PySide6.QtCore import QSize, Qt, QThread, QThreadPool, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFontMetrics,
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
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QSystemTrayIcon,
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
from ..config import (
    AI_ENGINES,
    QA_ACCEPTANCE_MODES,
    SW_LAUNCH_POLICIES,
    AppConfig,
    atomic_write_text,
    canonicalize_path,
)
from ..dedup import (
    DUPLICATE_TAG,
    DiskModelDuplicateGroup,
    DuplicateGroup,
    DuplicateReport,
    RestoreQuarantineReport,
    find_duplicate_disk_models,
    find_duplicate_tasks,
    list_quarantine_batches,
    list_trash_batches,
    order_groups_for_propagation,
    quarantine_disk_model_duplicates,
    quarantine_duplicate_tasks,
    resolve_quarantine_root,
    resolve_trash_root,
    reuse_canonical_spec_on_duplicate,
)
from ..defect_patch import (
    REWORK_LESSONS_HEADER,
    TaskPatchBackup,
    can_use_incremental_patch,
    cleanup_task_patch_backup,
    create_task_patch_backup,
    export_rework_lessons_report,
    filter_issues_for_rework,
    format_recent_rework_lessons,
    restore_task_patch_backup,
    should_prefer_full_rework_over_patch,
)
from ..excel_tracker import (
    export_progress_excel,
    guess_drawing_no_from_filename,
    is_placeholder_drawing_no,
    load_bom_excel,
    normalize_drawing_no,
    reconcile_tasks_with_disk_outputs,
    resolve_best_drawing_no,
)
from ..folder_scanner import is_ignored_dir_name, is_ignored_file_name, scan_folders
from ..model_router import is_auto_model, route_model_for_analyze, route_model_for_script
from ..openai_agent import CodexCLIAgent
from ..physics_validator import (
    ValidationResult,
    classify_qa_repair_action,
    evaluate_qa_report_acceptance,
    evaluate_task_qa_acceptance,
    needs_qa_repair,
    validate_blueprint_spec,
)
from ..platform_utils import open_path_in_os
from ..presets import get_demo_presets
from ..quality_score import compute_task_quality_score, parse_task_qa_issues
from ..quote_bridge import (
    partition_quote_ready_tasks,
    resolve_quote_workspace_dir,
    task_records_to_part_items,
)
from ..project_store import (
    BackupInfo,
    EquipmentProjectPackage,
    ProjectStoreError,
    ReconcileModifiedItem,
    ReconciliationReport,
    accept_modified_task_spec,
    compute_file_md5,
    ensure_package_dir_name,
    is_project_package_dir,
    reconcile_imported_tasks,
    sync_folder_manifests_for_tasks,
)
from ..schemas import (
    BlueprintSpec,
    PRESET_DOCUMENT_TAGS,
    QAIssue,
    QAReport,
    SW_STATUS_SKIPPED,
    TaskRecord,
    TokenUsageStats,
    detect_non_part_filename,
    format_non_part_skip_reason,
    format_qa_issues_for_patch,
    format_qa_rework_feedback,
    format_token_count,
    is_non_part_spec,
    is_qa_failed,
    is_qa_passed,
    is_task_non_part,
    is_task_rework_awaiting_qa,
    is_task_reworked_unpassed,
    normalize_task_tags,
    record_task_rework_failure,
)
from ..sw_engine import BuildOutput
from ..sidecar_store import (
    ensure_companion_dirs,
    hydrate_task_from_sidecar,
    resolve_companion_layout,
    save_sidecar_json,
    sync_sidecars_for_tasks,
)
from ..sw_remote import RemoteSWModelingServer
from ..task_queue import ManagedRunQueue, QueueEntryView, format_auto_tier_label
from ..updater import UpdateInfo
from ..version import APP_NAME, APP_VERSION
from ..workers import (
    GeminiAnalyzeRunnable,
    GeminiQARunnable,
    ImportIngestWorker,
    PackageReconcileArchiveWorker,
    PackageReconcileResult,
    ProjectSWProxy,
    SolidWorksQueueWorker,
)
from .duplicate_dialog import DuplicateCheckDialog, prompt_and_restore_quarantine_batch
from .file_manager_dialog import (
    ProjectFileManagerDialog,
    _prompt_rename_source_file,
    _prompt_target_folder,
)
from .folder_import_dialog import MultiFolderImportDialog
from .icons import make_icon
from .image_viewer import ImageViewerWidget
from .project_panel import (
    ProjectExplorerPanel,
    task_has_completed_sw_artifacts,
    task_has_recoverable_completed_spec,
    task_is_analyzed_complete,
    task_is_sw_complete,
    task_matches_panel_filter,
)
from .qa_detail_dialog import (
    ManualDefectDialog,
    QADetailDialog,
    _CATEGORY_LABELS as _QA_CAT_LABELS,
    _DEFECT_TYPE_LABELS as _QA_TYPE_LABELS,
    build_defect_markers,
)
from .settings_dialog import SettingsDialog
from .sw_server_dialog import SWRemoteServerDialog
from .task_queue_dialog import TaskQueueDialog
from .styles import THEME_ORDER, THEMES, ThemePalette, get_theme_palette, get_theme_qss
from .update_dialog import UpdateCheckThread, UpdateDialog
from .workspace_wizard import WorkspaceWizardDialog


IMG_EXTS = ALL_SUPPORTED_EXTS

ENGINE_SHORT_LABELS: Dict[str, str] = {
    "antigravity_cli": "Antigravity CLI",
    "antigravity_bridge": "Antigravity 桥接",
    "gemini_api": "Gemini API",
    "openai_api": "OpenAI / GPT API",
    "codex_cli": "Codex CLI",
}

ACTIVE_STATUS_TOKENS: Tuple[str, ...] = (
    "排队",
    "识图中",
    "生成脚本",
    "等待AGY",
    "建模中",
    "质检中",
    "自愈纠错",
    "执行",
)


def _classify_analyzed_spec(
    spec: BlueprintSpec,
    val: Optional[ValidationResult] = None,
) -> Tuple[str, str, ValidationResult]:
    """Classify a BlueprintSpec into (status, notes, validation_result)."""
    validation = validate_blueprint_spec(spec) if val is None else val
    if is_non_part_spec(spec):
        return "完成(非零件图)", format_non_part_skip_reason(spec), validation
    all_warns = list(spec.warnings) + list(validation.warnings)
    status = "完成" if not all_warns else "完成(待复核)"
    notes = "；".join(all_warns) if all_warns else f"识别成功({spec.category})"
    return status, notes, validation


def _has_recoverable_completed_spec(task: TaskRecord) -> bool:
    """Return True when task holds a valid non-unreadable spec (and custom script when required)."""
    return task_has_recoverable_completed_spec(task)


def is_task_analyzed_complete(task: TaskRecord) -> bool:
    """Return True when a task already has a complete, usable blueprint recognition result."""
    return task_is_analyzed_complete(task)


def has_completed_sw_artifacts(task: TaskRecord) -> bool:
    """Return True when at least one exported SolidWorks/drawing artifact exists on disk."""
    return task_has_completed_sw_artifacts(task)


def is_task_sw_complete(task: TaskRecord) -> bool:
    """Return True when a task finished SolidWorks modeling and still has artifacts on disk."""
    return task_is_sw_complete(task)


def _sync_task_non_part_status(task: TaskRecord, spec: BlueprintSpec) -> bool:
    """Sync SW/inspection skip statuses with task/spec non-part classification and return True if non-part."""
    if bool(task.manual_non_part) or is_non_part_spec(spec):
        if not has_completed_sw_artifacts(task):
            task.sw_status = SW_STATUS_SKIPPED
            task.qa_status = SW_STATUS_SKIPPED
        return True
    if task.sw_status == SW_STATUS_SKIPPED:
        task.sw_status = "待建模"
    if task.qa_status == SW_STATUS_SKIPPED:
        task.qa_status = "未质检"
    return False


def _restore_prior_complete_status_if_valid(
    task: TaskRecord,
    update_notes: bool = False,
    *,
    require_custom_script: bool = True,
) -> bool:
    """Restore completed or MD5-modified analyze_status if task holds a valid spec.

    Defaults to `require_custom_script=True` so Step-2 quota failures on `custom_script`
    tasks without a generated script remain marked failed (v1.2.0 contract).
    """
    if not task_has_recoverable_completed_spec(task, require_custom_script=require_custom_script):
        return False
    spec = task.get_spec()
    if spec is None:
        return False
    if task.md5_state == "modified":
        task.analyze_status = "待复核(MD5变化)"
        if update_notes:
            task.notes = (
                "图纸文件MD5已变化（可能为改版或仅重存），已保留旧规格与脚本；"
                "右键可选择【沿用旧规格并更新MD5】或【重新AI识图】"
            )
        return True
    status, notes, _val = _classify_analyzed_spec(spec)
    task.analyze_status = status
    if update_notes:
        task.notes = notes
    return True


def _normalize_loaded_task_statuses(task: TaskRecord) -> bool:
    """Reset stale transient statuses left over from a previous crash or restart."""
    changed = False
    if task.rework_pending:
        task.rework_pending = False
        changed = True
    if any(tok in task.analyze_status for tok in ACTIVE_STATUS_TOKENS):
        if not _restore_prior_complete_status_if_valid(task, require_custom_script=False):
            task.analyze_status = "待识图"
        changed = True
    elif "失败" in task.analyze_status and is_quota_exhausted_error(task.notes):
        if _restore_prior_complete_status_if_valid(task, update_notes=True, require_custom_script=True):
            changed = True
    if any(tok in task.sw_status for tok in ACTIVE_STATUS_TOKENS):
        task.sw_status = "完成" if has_completed_sw_artifacts(task) else "待建模"
        changed = True
    if any(tok in task.qa_status for tok in ACTIVE_STATUS_TOKENS):
        task.qa_status = "未质检"
        changed = True
    spec = task.get_spec()
    if spec is not None:
        old_sw, old_qa = task.sw_status, task.qa_status
        _sync_task_non_part_status(task, spec)
        if task.sw_status != old_sw or task.qa_status != old_qa:
            changed = True
        if is_placeholder_drawing_no(task.drawing_number):
            healed = resolve_best_drawing_no(
                spec.drawing_number,
                task.drawing_number,
                task.source_path,
                task.image_path,
            )
            if healed and healed != task.drawing_number:
                task.drawing_number = healed
                changed = True
    elif is_placeholder_drawing_no(task.drawing_number):
        healed = resolve_best_drawing_no("", task.drawing_number, task.source_path, task.image_path)
        if healed and healed != task.drawing_number:
            task.drawing_number = healed
            changed = True
    if spec is None and task.manual_non_part and not has_completed_sw_artifacts(task):
        if task.sw_status != SW_STATUS_SKIPPED:
            task.sw_status = SW_STATUS_SKIPPED
            changed = True
        if task.qa_status != SW_STATUS_SKIPPED:
            task.qa_status = SW_STATUS_SKIPPED
            changed = True
    return changed


def _task_source_key(task: TaskRecord) -> str:
    src = task.source_path or task.image_path
    if src:
        return os.path.normcase(os.path.abspath(src))
    return f"__no_path__:{task.task_id}"


def _write_folder_state_safely(
    state_file: Path,
    tasks_list: Sequence[TaskRecord],
    *,
    allow_empty_overwrite: bool,
) -> Tuple[bool, str]:
    """Atomically write folder-mode state JSON while blocking accidental empty overwrites."""
    try:
        existing_size = state_file.stat().st_size
        is_existing = state_file.is_file()
    except FileNotFoundError:
        is_existing = False
        existing_size = 0
    if len(tasks_list) == 0 and not allow_empty_overwrite and is_existing and existing_size > 16:
        return (
            False,
            f"[状态保护] 已阻止空列表覆盖已有项目进度文件 {state_file.name}。",
        )
    if is_existing and existing_size > 1024:
        bak_path = state_file.with_name(state_file.name + ".bak")
        tmp_bak = state_file.parent / (
            f".{bak_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        try:
            shutil.copyfile(state_file, tmp_bak)
            os.replace(tmp_bak, bak_path)
        except OSError as exc:
            logger.warning("备份项目进度文件失败 (%s -> %s): %s", state_file, bak_path, exc)
            try:
                if tmp_bak.exists():
                    tmp_bak.unlink()
            except OSError:
                pass
    payload = [t.model_dump() for t in tasks_list]
    atomic_write_text(
        state_file,
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return True, ""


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
        "archive_finished",
        "archive_failed",
        "result_ready",
        "sw_connection_changed",
        "sw_pool_status_changed",
        "task_started",
        "task_log",
        "task_usage",
        "task_finished",
        "task_skipped",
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
            open_path_in_os(target)
        except OSError as e:
            QMessageBox.warning(self, "无法打开目录", f"无法打开桥接目录：\n{target}\n\n{e}")

    def _toggle_auto_sw(self, checked: bool):
        self.cfg.auto_build_sw_after_analyze = checked
        self.cfg.save_preserving_shell_session()

    def _copy_prompt(self):
        QApplication.clipboard().setText(self.prompt_text)


class ReconciliationReportDialog(QDialog):
    """Displays MD5 reconciliation hits, modified files, moved/missing drawings, and new drawings."""

    def __init__(
        self,
        report: Optional[ReconciliationReport],
        parent=None,
        palette: Optional[ThemePalette] = None,
    ):
        super().__init__(parent)
        self._report = report
        pal = palette or get_theme_palette("dark_cad")
        self.setWindowTitle("MD5 与缺失图纸比对报告")
        self.resize(780, 500)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        summary_txt = report.summary_line() if report is not None else "本次会话尚未产生图纸导入 MD5 比对记录。"
        self.lbl_summary = QLabel(summary_txt)
        self.lbl_summary.setObjectName("infoBanner")
        self.lbl_summary.setWordWrap(True)
        v.addWidget(self.lbl_summary)

        self.tabs = QTabWidget()
        v.addWidget(self.tabs, stretch=1)

        def _make_table(headers: List[str], rows: List[List[str]]) -> QTableWidget:
            tbl = QTableWidget(len(rows), len(headers))
            tbl.setHorizontalHeaderLabels(headers)
            tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            tbl.setAlternatingRowColors(True)
            tbl.verticalHeader().setVisible(False)
            hdr = tbl.horizontalHeader()
            for col_idx in range(len(headers)):
                mode = QHeaderView.ResizeMode.Stretch if col_idx == len(headers) - 1 else QHeaderView.ResizeMode.ResizeToContents
                hdr.setSectionResizeMode(col_idx, mode)
            for r_idx, row_vals in enumerate(rows):
                for c_idx, val in enumerate(row_vals):
                    tbl.setItem(r_idx, c_idx, QTableWidgetItem(str(val)))
            return tbl

        miss_rows: List[List[str]] = []
        if report is not None:
            for item in report.missing_files:
                miss_rows.append(["缺失", item.drawing_number or "-", item.filename, item.folder])
            for item in report.moved_files:
                miss_rows.append(["已迁移", item.drawing_number or "-", item.old_filename, f"{item.old_folder} -> {item.new_path}"])
        self.tbl_missing = _make_table(["类型", "图号", "原文件名", "原目录 / 迁移目标"], miss_rows)
        self.tabs.addTab(self.tbl_missing, f"缺失与迁移 ({len(miss_rows)})")

        mod_rows: List[List[str]] = []
        if report is not None:
            for item in report.modified_files:
                mod_rows.append([item.drawing_number or "-", item.filename, item.match_reason, f"{item.old_md5[:10]} -> {item.new_md5[:10]}"])
        self.tbl_modified = _make_table(["图号", "文件名", "匹配方式", "MD5 变化"], mod_rows)
        self.tabs.addTab(self.tbl_modified, f"图纸变动 ({len(mod_rows)})")

        exact_rows: List[List[str]] = []
        if report is not None:
            for item in report.exact_hits:
                exact_rows.append([item.drawing_number or "-", item.filename, item.source_origin, item.file_md5[:12]])
        self.tbl_exact = _make_table(["图号", "文件名", "缓存来源", "MD5"], exact_rows)
        self.tabs.addTab(self.tbl_exact, f"命中MD5缓存 ({len(exact_rows)})")

        new_rows: List[List[str]] = []
        if report is not None:
            for item in report.new_files:
                new_rows.append([item.drawing_number or "-", item.filename, item.file_md5[:12]])
        self.tbl_new = _make_table(["图号", "文件名", "MD5"], new_rows)
        self.tabs.addTab(self.tbl_new, f"新增图纸 ({len(new_rows)})")

        if miss_rows:
            self.tabs.setCurrentIndex(0)
        elif mod_rows:
            self.tabs.setCurrentIndex(1)
        elif exact_rows:
            self.tabs.setCurrentIndex(2)
        else:
            self.tabs.setCurrentIndex(3)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.setIconSize(QSize(14, 14))
        btn_close.setIcon(make_icon("check", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        v.addLayout(btn_row)


class RestoreBackupDialog(QDialog):
    """Select a timestamped rolling backup of `.bp2sw_project.db` to restore."""

    def __init__(
        self,
        backups: Sequence[BackupInfo],
        parent=None,
        palette: Optional[ThemePalette] = None,
    ):
        super().__init__(parent)
        self._backups: List[BackupInfo] = list(backups)
        pal = palette or get_theme_palette("dark_cad")
        self.setWindowTitle("从本地备份恢复项目数据库")
        self.resize(640, 380)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        banner = QLabel(
            "请选择要恢复的本地备份。恢复前将自动先为当前数据库创建一份安全备份，并校验所选备份完整性。"
        )
        banner.setObjectName("infoBanner")
        banner.setWordWrap(True)
        v.addWidget(banner)

        self.tbl = QTableWidget(len(self._backups), 3)
        self.tbl.setHorizontalHeaderLabels(["备份文件名", "创建时间", "大小"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        for row_idx, info in enumerate(self._backups):
            size_kb = f"{info.size_bytes / 1024.0:.1f} KB" if info.size_bytes >= 1024 else f"{info.size_bytes} B"
            self.tbl.setItem(row_idx, 0, QTableWidgetItem(info.filename))
            self.tbl.setItem(row_idx, 1, QTableWidgetItem(info.created_at))
            self.tbl.setItem(row_idx, 2, QTableWidgetItem(size_kb))
        v.addWidget(self.tbl, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_restore = QPushButton("恢复所选备份")
        self.btn_restore.setObjectName("primaryBtn")
        self.btn_restore.setIconSize(QSize(14, 14))
        self.btn_restore.setIcon(make_icon("database", "#ffffff", disabled_color=pal.text_disabled, size=14))
        self.btn_restore.setEnabled(bool(self._backups))
        self.btn_restore.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_restore)
        v.addLayout(btn_row)

        if self._backups:
            self.tbl.selectRow(0)
        self.tbl.itemSelectionChanged.connect(self._sync_btn)

    def _sync_btn(self) -> None:
        self.btn_restore.setEnabled(self.selected_backup() is not None)

    def selected_backup(self) -> Optional[BackupInfo]:
        rows = self.tbl.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        if 0 <= idx < len(self._backups):
            return self._backups[idx]
        return None


class TagEditDialog(QDialog):
    """Modal dialog for batch managing document tags (preset checkboxes + custom input + mode)."""

    def __init__(
        self,
        *,
        task_count: int = 1,
        initial_tags: Optional[Sequence[str]] = None,
        parent=None,
        palette: Optional[ThemePalette] = None,
    ):
        super().__init__(parent)
        pal = palette or get_theme_palette("dark_cad")
        self.setWindowTitle("管理文档标记 / 标签")
        self.resize(460, 320)

        init_norm = normalize_task_tags(list(initial_tags or ()))
        preset_set = set(PRESET_DOCUMENT_TAGS)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        lbl_head = QLabel(f"正在编辑 {max(1, int(task_count))} 项图纸的文档标记（支持多标签组合与筛选）：")
        lbl_head.setObjectName("infoBanner")
        lbl_head.setWordWrap(True)
        v.addWidget(lbl_head)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        lbl_mode = QLabel("编辑模式:")
        self.cb_mode = QComboBox()
        self.cb_mode.addItem("追加标记（保留已有标记并合并新选标记）", "append")
        self.cb_mode.addItem("覆盖标记（用下方选中的标记替换原有标记）", "replace")
        self.cb_mode.addItem("清空标记（移除所选图纸的全部标记）", "clear")
        self.cb_mode.currentIndexChanged.connect(self._sync_inputs_enabled)
        mode_row.addWidget(lbl_mode)
        mode_row.addWidget(self.cb_mode, stretch=1)
        v.addLayout(mode_row)

        grp_presets = QGroupBox("常用预设标记")
        grp_v = QVBoxLayout(grp_presets)
        grp_v.setSpacing(6)
        self.preset_checks: Dict[str, QCheckBox] = {}
        row_layout: Optional[QHBoxLayout] = None
        for idx, tag_name in enumerate(PRESET_DOCUMENT_TAGS):
            if idx % 4 == 0:
                row_layout = QHBoxLayout()
                row_layout.setSpacing(10)
                grp_v.addLayout(row_layout)
            chk = QCheckBox(tag_name)
            chk.setChecked(tag_name in init_norm)
            self.preset_checks[tag_name] = chk
            assert row_layout is not None
            row_layout.addWidget(chk)
        if row_layout is not None:
            row_layout.addStretch(1)
        v.addWidget(grp_presets)

        lbl_custom = QLabel("自定义标签（英文或中文逗号分隔）:")
        v.addWidget(lbl_custom)
        self.ed_custom_tags = QLineEdit()
        self.ed_custom_tags.setPlaceholderText("例如：A类关键件, 首件验证, 需热处理")
        custom_init = [t for t in init_norm if t not in preset_set]
        if custom_init:
            self.ed_custom_tags.setText(", ".join(custom_init))
        v.addWidget(self.ed_custom_tags)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("应用标记")
        self.btn_ok.setObjectName("primaryBtn")
        self.btn_ok.setIconSize(QSize(14, 14))
        self.btn_ok.setIcon(make_icon("check", "#ffffff", disabled_color=pal.text_disabled, size=14))
        self.btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_ok)
        v.addLayout(btn_row)

        self._sync_inputs_enabled()

    def _sync_inputs_enabled(self) -> None:
        is_clear = self.selected_mode() == "clear"
        for chk in self.preset_checks.values():
            chk.setEnabled(not is_clear)
        self.ed_custom_tags.setEnabled(not is_clear)

    def selected_mode(self) -> str:
        return str(self.cb_mode.currentData() or "append")

    def selected_tags(self) -> List[str]:
        if self.selected_mode() == "clear":
            return []
        picked = [name for name, chk in self.preset_checks.items() if chk.isChecked()]
        custom = normalize_task_tags(self.ed_custom_tags.text())
        return normalize_task_tags(picked + custom, max_tags=20)

    @staticmethod
    def apply_tags_to_list(
        existing: Sequence[str],
        chosen: Sequence[str],
        mode: str,
    ) -> List[str]:
        if mode == "clear":
            return []
        if mode == "replace":
            return normalize_task_tags(list(chosen), max_tags=20)
        return normalize_task_tags(list(existing) + list(chosen), max_tags=20)


class MainWindow(QMainWindow):
    _async_log_requested = Signal(str)
    _async_save_reschedule = Signal()
    project_tab_meta_changed = Signal(str, str, str, str)  # project_id, title, badge_text, tooltip_path
    open_project_in_new_tab_requested = Signal(str)
    new_project_tab_requested = Signal(str)
    close_current_tab_requested = Signal()
    exit_application_requested = Signal()
    theme_changed = Signal(str)
    shell_section_changed = Signal(str)

    def __init__(
        self,
        *,
        embedded_in_shell: bool = False,
        project_id: str = "",
        shared_sw_worker: Optional[SolidWorksQueueWorker] = None,
        initial_package_path: Optional[str] = None,
        skip_startup_restore: bool = False,
        skip_auto_update_check: bool = False,
    ):
        super().__init__()
        self.embedded_in_shell: bool = bool(embedded_in_shell)
        self.project_id: str = (project_id or "").strip() or f"proj_{uuid.uuid4().hex[:8]}"
        self._uses_shared_sw_worker: bool = shared_sw_worker is not None
        self._initial_package_path: Optional[str] = (
            str(initial_package_path).strip() if initial_package_path else None
        )
        self._skip_startup_restore: bool = bool(skip_startup_restore)
        self._skip_auto_update_check: bool = bool(skip_auto_update_check)
        self._sw_proxy: Optional[ProjectSWProxy] = None
        self._project_cancel_event = threading.Event()
        self._show_3d_back: bool = False

        self.cfg = AppConfig.load()
        self.tasks: List[TaskRecord] = []
        self.task_map: Dict[str, TaskRecord] = {}
        self._task_row_index: Dict[str, int] = {}
        self.bom_data: Dict[str, Dict] = {}
        self.current_task_id: Optional[str] = None
        self._active_runnables = []
        self._live_runnable_ids: Set[int] = set()
        self._batch_cancel_events: List[threading.Event] = []
        self._pending_reanalyze_snapshots: Dict[str, dict] = {}
        self._qa_repair_pending_build: Set[str] = set()
        self._qa_prev_status: Dict[str, str] = {}
        self._patch_backups: Dict[str, TaskPatchBackup] = {}
        self._awaiting_patch_qa: Set[str] = set()
        self._active_patch_builds: Set[str] = set()
        self._active_rework_kinds: Dict[str, str] = {}
        self._queues_cancelled: bool = False
        self._quota_breaker_tripped: bool = False
        self._quota_paused_banner: str = ""
        self._quota_dialog_open: bool = False
        if not self.embedded_in_shell:
            AntigravityCLIAgent.reset_cancel()
            CodexCLIAgent.reset_cancel()
        self._update_thread: Optional[UpdateCheckThread] = None
        self._latest_update_info: Optional[UpdateInfo] = None
        # Active background job tracker: key=(kind, tid) -> (stage_text, start_epoch)
        self._running_jobs: Dict[Tuple[str, str], Tuple[str, float]] = {}
        self._populating_table = False
        self._sort_column: Optional[int] = None
        self._sort_order: Qt.SortOrder = Qt.SortOrder.AscendingOrder
        self._log_expanded = True
        self._last_log_height = 125
        self._theme_palette: ThemePalette = get_theme_palette(self.cfg.theme)
        self._sw_state: Optional[bool] = None
        self._sw_remote_server: Optional[RemoteSWModelingServer] = None
        self._sw_ready_workers: int = 0
        self._sw_target_workers: int = max(1, int(self.cfg.sw_parallel_workers))
        self._sw_aux_fallback: bool = False
        self._theme_actions: Dict[str, QAction] = {}
        self._activity_running = False
        self._activity_slow = False
        self._batch_run_started_at: float = 0.0
        self._batch_completed_count: int = 0
        self._batch_last_progress_at: float = 0.0
        self._batch_ok_count: int = 0
        self._batch_fail_count: int = 0
        self._batch_skip_count: int = 0
        self._batch_was_active: bool = False
        self._batch_last_stage_label: str = ""
        self._batch_cancelled_by_user: bool = False
        self._batch_total_target: int = 0
        self._stage_active_cache: Dict[str, bool] = {}
        self._stage_tip_cache: Dict[str, str] = {}
        self._tray_icon: Optional[QSystemTrayIcon] = None
        self._import_worker: Optional[ImportIngestWorker] = None
        self._archive_worker: Optional[PackageReconcileArchiveWorker] = None
        self._package_scope_generation: int = 0
        self._pending_import_batches: List[List[Tuple[str, str]]] = []
        self._pending_import_scanned_dirs: List[List[str]] = []
        self._pending_import_extra_modified: List[List[ReconcileModifiedItem]] = []
        self._current_import_tasks: List[TaskRecord] = []
        self._current_import_scanned_dirs: List[str] = []
        self._current_import_extra_modified: List[ReconcileModifiedItem] = []
        self._import_dirty_count: int = 0
        self._closing: bool = False
        self._saving_state: bool = False
        self._state_dirty: bool = False
        self._user_cleared_all_tasks: bool = False
        self._save_state_lock = threading.Lock()
        self._save_state_commit_lock = threading.Lock()
        self._sidecar_write_versions: Dict[str, int] = {}
        self._save_state_seq: int = 0
        self._save_state_committed_seq: int = 0
        self._save_state_thread: Optional[threading.Thread] = None
        self._excel_export_lock = threading.Lock()
        self._excel_commit_lock = threading.Lock()
        self._excel_export_seq: int = 0
        self._excel_committed_seq: int = 0
        self._excel_dirty: bool = False
        self._excel_pending_snapshot: Optional[Tuple[int, List[TaskRecord], str]] = None
        self._excel_export_thread: Optional[threading.Thread] = None
        self._spec_valid_cache: Dict[str, Tuple[str, bool, bool]] = {}
        self._path_exists_cache: Dict[str, Tuple[bool, float]] = {}
        self._deferred_ui_refresh_fs: bool = False
        self._active_package: Optional[EquipmentProjectPackage] = None
        self._last_bom_path: str = ""
        self._last_reconciliation_report: Optional[ReconciliationReport] = None
        self._duplicate_report: DuplicateReport = DuplicateReport()
        self._warned_readonly_folders: Set[str] = set()
        self._panel_filter_kind: str = "all"
        self._panel_filter_value: str = ""
        self._startup_wizard_checked: bool = False
        self._default_unchecked_task_ids: Set[str] = set()
        self._auto_filename_skipped_ids: Set[str] = set()
        self._pending_tab_images: Dict[int, List[Tuple[ImageViewerWidget, str, int]]] = {}
        self._rendered_tab_specs: Dict[int, Tuple[Tuple[int, str, int, int, int], ...]] = {}
        self.quote_workbench: Optional[MfgQuoteMainWindow] = None
        self._last_quote_sync_sig: Optional[Tuple[object, ...]] = None
        self._shell_section: str = "blueprint"
        self._last_quote_section: str = "process"
        self._syncing_shell_section: bool = False
        self._applying_shared_rates: bool = False
        self._preview_debounce_timer = QTimer(self)
        self._preview_debounce_timer.setSingleShot(True)
        self._preview_debounce_timer.setInterval(45)
        self._preview_debounce_timer.timeout.connect(self._flush_active_tab_preview)

        self.thread_pool = QThreadPool(self)
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
        self._run_queue = ManagedRunQueue()
        self._queue_dialog: Optional[TaskQueueDialog] = None
        self._runnable_queue_keys: Dict[int, Tuple[str, str]] = {}

        if shared_sw_worker is not None:
            self._sw_proxy = ProjectSWProxy(shared_sw_worker, project_id=self.project_id, parent=self)
            self.sw_worker = self._sw_proxy
        else:
            self.sw_worker = SolidWorksQueueWorker(dataclasses.replace(self.cfg))
        self.sw_worker.sw_connection_changed.connect(self._on_sw_connection_changed)
        if hasattr(self.sw_worker, "sw_pool_status_changed"):
            self.sw_worker.sw_pool_status_changed.connect(self._on_sw_pool_status_changed)
        self.sw_worker.task_started.connect(self._on_sw_started)
        self.sw_worker.task_log.connect(self._on_sw_log)
        if hasattr(self.sw_worker, "task_usage"):
            self.sw_worker.task_usage.connect(self._on_sw_usage)
        self.sw_worker.task_finished.connect(self._on_sw_finished)
        if hasattr(self.sw_worker, "task_skipped"):
            self.sw_worker.task_skipped.connect(self._on_sw_skipped)
        self.sw_worker.task_failed.connect(self._on_sw_failed)

        self.setWindowTitle(f"蓝图转 SolidWorks 智能工作台 v{APP_VERSION} (Antigravity / Gemini + SolidWorks 2016–2026)")
        self.setAcceptDrops(True)
        self.resize(1540, 920)
        self._build_ui()
        if self.embedded_in_shell:
            self.menuBar().setVisible(False)
        self._load_saved_state()
        self._apply_theme(self.cfg.theme, save=False, emit_signal=False)
        self._refresh_selection_and_pipeline_counts()
        self._refresh_stop_button_state()
        self._emit_tab_meta()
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

        # Coalesced deferred UI refresh (ProjectExplorerPanel + duplicate scan)
        self._deferred_ui_refresh_timer = QTimer(self)
        self._deferred_ui_refresh_timer.setSingleShot(True)
        self._deferred_ui_refresh_timer.setInterval(180)
        self._deferred_ui_refresh_timer.timeout.connect(self._flush_deferred_ui_refresh)

        # Debounced non-blocking state persistence & throttled async Excel progress export
        self._save_state_timer = QTimer(self)
        self._save_state_timer.setSingleShot(True)
        self._save_state_timer.setInterval(1200)
        self._save_state_timer.timeout.connect(self._flush_save_state_async)

        self._async_log_requested.connect(
            self._on_async_log_requested,
            Qt.ConnectionType.QueuedConnection,
        )
        self._async_save_reschedule.connect(
            self._on_async_save_reschedule,
            Qt.ConnectionType.QueuedConnection,
        )

        self._excel_export_timer = QTimer(self)
        self._excel_export_timer.setSingleShot(True)
        self._excel_export_timer.setInterval(15000)
        self._excel_export_timer.timeout.connect(self._flush_excel_export_async)

        # Silent startup check for new GitHub Release (3s after UI loads)
        if self.cfg.auto_check_updates and not self._skip_auto_update_check:
            QTimer.singleShot(3000, lambda: self._check_for_updates(silent=True))

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _populate_selection_menu(self, menu: QMenu) -> None:
        """Populate categorized batch selection actions (zero emojis, visible rows only)."""
        menu.addAction("全选", lambda: self._batch_check("all"))
        menu.addAction("取消全选", lambda: self._batch_check("none"))
        menu.addAction("反选", lambda: self._batch_check("invert"))
        menu.addAction("仅选待办 (SW未完成)", lambda: self._batch_check("todo"))
        menu.addAction("仅选当前高亮行", lambda: self._batch_check("highlighted"))
        menu.addAction("仅选重复副本", lambda: self._batch_check("duplicates"))
        menu.addSeparator()

        m_ai = menu.addMenu("按识图情况")
        m_ai.addAction("待识图 / 未完成", lambda: self._batch_check("ai_todo"))
        m_ai.addAction("已识图完成", lambda: self._batch_check("ai_done"))
        m_ai.addAction("待复核 / MD5变动", lambda: self._batch_check("ai_review"))
        m_ai.addAction("识图失败", lambda: self._batch_check("ai_failed"))
        m_ai.addAction("非零件图 (已跳过)", lambda: self._batch_check("non_part"))

        m_sw = menu.addMenu("按 SW 建模情况")
        m_sw.addAction("可建模待办 (已识图·未建模)", lambda: self._batch_check("sw_todo"))
        m_sw.addAction("SW 建模已完成", lambda: self._batch_check("sw_done"))
        m_sw.addAction("SW 建模失败", lambda: self._batch_check("sw_failed"))

        m_qa = menu.addMenu("按质检 (QA) 情况")
        m_qa.addAction("待质检 (已建模·未质检)", lambda: self._batch_check("qa_todo"))
        m_qa.addAction("排除已通过质检（仅选未过/未检）", lambda: self._batch_check("qa_not_passed"))
        m_qa.addAction("质检已通过", lambda: self._batch_check("qa_passed"))
        m_qa.addAction("质检未通过 / 需返工", lambda: self._batch_check("qa_failed"))
        m_qa.addSeparator()
        m_qa.addAction("3D 得分 < 70（高优先重做 3D）", lambda: self._batch_check("qa_3d_severe"))
        m_qa.addAction("3D 未达标（< 及格线，需修 3D）", lambda: self._batch_check("qa_3d_below_pass"))
        m_qa.addAction("3D 已达标（>= 及格线）", lambda: self._batch_check("qa_3d_passed"))
        m_qa.addSeparator()
        m_qa.addAction("返工后仍未通过（>= 1 次）", lambda: self._batch_check("qa_rework_failed"))
        m_qa.addAction("高频顽固缺陷（返工未过 >= 2 次，优先提炼教训）", lambda: self._batch_check("qa_rework_stubborn"))
        m_qa.addAction("返工待复检零件", lambda: self._batch_check("qa_rework_awaiting"))
        m_qa.addSeparator()
        if not hasattr(self, "act_sel_qa_3d_only_mode"):
            self.act_sel_qa_3d_only_mode = QAction("验收口径：仅验 3D 模型（0 Token 立即重算）", self)
            self.act_sel_qa_3d_only_mode.setCheckable(True)
            self.act_sel_qa_3d_only_mode.setChecked(self.cfg.qa_acceptance_mode == "3d_only")
            self.act_sel_qa_3d_only_mode.triggered.connect(
                lambda checked=False: self._set_qa_acceptance_mode("3d_only" if checked else "3d_and_2d")
            )
        m_qa.addAction(self.act_sel_qa_3d_only_mode)

    def _build_menu_bar(self):
        mb = self.menuBar()
        mb.clear()

        # 文件(&F)
        m_file = mb.addMenu("文件(&F)")

        # --- 项目与标签页 ---
        self.act_file_new_pkg = QAction("新建设备项目包 (.bp2sw)...", self)
        self.act_file_new_pkg.setShortcut(QKeySequence("Ctrl+N"))
        self.act_file_new_pkg.triggered.connect(lambda _c=False: self._ui_create_project_package())
        m_file.addAction(self.act_file_new_pkg)

        self.act_file_open_pkg = QAction("打开已有项目包 (.bp2sw)...", self)
        self.act_file_open_pkg.setShortcut(QKeySequence("Ctrl+O"))
        self.act_file_open_pkg.triggered.connect(self._ui_open_project_package)
        m_file.addAction(self.act_file_open_pkg)

        self.act_file_open_pkg_new_tab = QAction("在新标签页打开项目包...", self)
        self.act_file_open_pkg_new_tab.setShortcut(QKeySequence("Ctrl+Shift+N"))
        self.act_file_open_pkg_new_tab.triggered.connect(self._ui_open_project_package_in_new_tab)
        m_file.addAction(self.act_file_open_pkg_new_tab)

        self.act_file_new_temp_tab = QAction("新建临时文件夹工作区标签页", self)
        self.act_file_new_temp_tab.triggered.connect(self._ui_new_temp_workspace_tab)
        m_file.addAction(self.act_file_new_temp_tab)

        self.menu_recent_packages = m_file.addMenu("最近打开的项目")
        self.menu_recent_packages.aboutToShow.connect(self._populate_recent_packages_menu)
        self._populate_recent_packages_menu()

        self.act_workspace_wizard = QAction("工作区与导入向导...", self)
        self.act_workspace_wizard.triggered.connect(self.open_workspace_wizard)
        m_file.addAction(self.act_workspace_wizard)

        self.act_file_close_tab = QAction("关闭当前项目标签页", self)
        self.act_file_close_tab.setShortcut(QKeySequence("Ctrl+W"))
        self.act_file_close_tab.triggered.connect(self._ui_close_current_tab)
        m_file.addAction(self.act_file_close_tab)

        m_file.addSeparator()

        # --- 导入图纸与清单 ---
        self.act_import_files = QAction("导入图纸/CAD文件...", self)
        self.act_import_files.setShortcut(QKeySequence("Ctrl+I"))
        self.act_import_files.triggered.connect(self._import_files)
        m_file.addAction(self.act_import_files)

        self.act_import_folder = QAction("导入文件夹...", self)
        self.act_import_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        self.act_import_folder.triggered.connect(self._import_folder)
        m_file.addAction(self.act_import_folder)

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

        # --- 项目包管理与导出 ---
        self.act_file_save = QAction("立即保存当前项目", self)
        self.act_file_save.setShortcut(QKeySequence("Ctrl+S"))
        self.act_file_save.triggered.connect(self._ui_save_project_now)
        m_file.addAction(self.act_file_save)

        self.act_file_pack = QAction("打包/另存为设备项目包 (.bp2sw)...", self)
        self.act_file_pack.triggered.connect(self._ui_pack_current_to_package)
        m_file.addAction(self.act_file_pack)

        self.menu_pkg_io = m_file.addMenu("项目包导入 / 导出 / 合并")
        self.act_file_export_zip = QAction("导出完整项目包 (.zip)...", self)
        self.act_file_export_zip.triggered.connect(self._ui_export_package_zip)
        self.menu_pkg_io.addAction(self.act_file_export_zip)

        self.act_file_import_zip = QAction("从 ZIP 导入项目包...", self)
        self.act_file_import_zip.triggered.connect(self._ui_import_package_zip)
        self.menu_pkg_io.addAction(self.act_file_import_zip)

        self.act_file_merge_pkg = QAction("合并其他项目包...", self)
        self.act_file_merge_pkg.triggered.connect(self._ui_merge_project_package)
        self.menu_pkg_io.addAction(self.act_file_merge_pkg)

        self.menu_db_backup = m_file.addMenu("数据库备份与还原")
        self.act_file_backup_now = QAction("立即创建数据库备份", self)
        self.act_file_backup_now.triggered.connect(self._ui_backup_package_now)
        self.menu_db_backup.addAction(self.act_file_backup_now)

        self.act_file_restore_backup = QAction("从历史备份还原...", self)
        self.act_file_restore_backup.triggered.connect(self._ui_restore_package_backup)
        self.menu_db_backup.addAction(self.act_file_restore_backup)

        self.act_file_open_backups = QAction("打开备份文件夹", self)
        self.act_file_open_backups.triggered.connect(self._open_package_backup_folder)
        self.menu_db_backup.addAction(self.act_file_open_backups)

        self.act_export_xlsx = QAction("导出进度表 (.xlsx)...", self)
        self.act_export_xlsx.setShortcut(QKeySequence("Ctrl+E"))
        self.act_export_xlsx.triggered.connect(self._export_excel)
        m_file.addAction(self.act_export_xlsx)

        self.act_open_out = QAction("打开当前项目 / 输出文件夹", self)
        self.act_open_out.triggered.connect(self._open_current_project_or_output_folder)
        m_file.addAction(self.act_open_out)

        m_file.addSeparator()

        # --- 退出 ---
        self.act_exit = QAction("退出程序", self)
        self.act_exit.setShortcut(QKeySequence("Ctrl+Q"))
        self.act_exit.triggered.connect(self._ui_exit_application)
        m_file.addAction(self.act_exit)

        # 任务(&T)
        m_task = mb.addMenu("任务(&T)")
        self._populate_selection_menu(m_task)

        m_task.addSeparator()

        act_redraw_batch = QAction("仅重出工程图（复用3D·0 Token）", self)
        act_redraw_batch.triggered.connect(self._run_batch_redraw_only)
        m_task.addAction(act_redraw_batch)

        self.act_task_patch_rework_failed = QAction("局部返工：质检未通过零件", self)
        self.act_task_patch_rework_failed.triggered.connect(
            lambda _c=False: self._run_batch_patch_rework(mode="qa_failed")
        )
        m_task.addAction(self.act_task_patch_rework_failed)

        self.act_task_full_rework_failed = QAction("全局返工：质检未通过零件", self)
        self.act_task_full_rework_failed.triggered.connect(
            lambda _c=False: self._run_batch_full_rework(mode="qa_failed")
        )
        m_task.addAction(self.act_task_full_rework_failed)

        self.act_task_qa_rework_only = QAction("视觉质检：仅复检返工零件", self)
        self.act_task_qa_rework_only.triggered.connect(lambda _c=False: self._run_rework_only_qa(mode="auto"))
        m_task.addAction(self.act_task_qa_rework_only)

        self.act_qa_3d_only_mode = QAction("质检验收口径：仅验 3D 模型（忽略 2D 漏标）", self)
        self.act_qa_3d_only_mode.setCheckable(True)
        self.act_qa_3d_only_mode.setChecked(self.cfg.qa_acceptance_mode == "3d_only")
        self.act_qa_3d_only_mode.triggered.connect(
            lambda checked=False: self._set_qa_acceptance_mode("3d_only" if checked else "3d_and_2d")
        )
        m_task.addAction(self.act_qa_3d_only_mode)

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
        self.act_refresh_workspace = QAction("刷新工作区与预览", self)
        self.act_refresh_workspace.setShortcut(QKeySequence("F5"))
        self.act_refresh_workspace.setToolTip(
            "重新读取磁盘项目状态、同步输出文件并刷新 3D/工程图预览缓存 (F5)；队列运行中时仅安全刷新预览与非运行任务"
        )
        self.act_refresh_workspace.triggered.connect(self._refresh_workspace)
        m_view.addAction(self.act_refresh_workspace)
        m_view.addSeparator()

        self.act_toggle_project_panel = QAction("显示左侧项目面板", self)
        self.act_toggle_project_panel.setCheckable(True)
        self.act_toggle_project_panel.setChecked(self.cfg.show_project_panel)
        self.act_toggle_project_panel.setShortcut(QKeySequence("Ctrl+B"))
        self.act_toggle_project_panel.toggled.connect(self._set_project_panel_visible)
        m_view.addAction(self.act_toggle_project_panel)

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
        act_reconnect.triggered.connect(self._on_sw_status_clicked)
        m_tools.addAction(act_reconnect)

        act_sw_server = QAction("远程 SolidWorks 建模中心...", self)
        act_sw_server.triggered.connect(self._open_sw_remote_server_dialog)
        m_tools.addAction(act_sw_server)

        act_reconcile_disk = QAction("从输出目录同步已完成建模状态", self)
        act_reconcile_disk.triggered.connect(self._manual_reconcile_disk_outputs)
        m_tools.addAction(act_reconcile_disk)

        act_dedup = QAction("图纸查重与去重...", self)
        act_dedup.triggered.connect(self._open_duplicate_check_dialog)
        m_tools.addAction(act_dedup)

        act_file_mgr = QAction("项目文件与目录管理...", self)
        act_file_mgr.triggered.connect(lambda: self._open_file_manager_dialog(initial_tab=0))
        m_tools.addAction(act_file_mgr)

        act_trash = QAction("打开 / 管理回收站 (99_回收站_Trash)...", self)
        act_trash.triggered.connect(lambda: self._open_file_manager_dialog(initial_tab=1))
        m_tools.addAction(act_trash)

        self.act_sync_excluded = QAction("整理同步屏蔽与非零件目录", self)
        self.act_sync_excluded.triggered.connect(self._sync_excluded_package_dir)
        m_tools.addAction(self.act_sync_excluded)

        act_open_bridge = QAction("打开 Antigravity 桥接目录", self)
        act_open_bridge.triggered.connect(self._open_bridge_folder)
        m_tools.addAction(act_open_bridge)

        act_export_rework_lessons = QAction("导出返工失败教训分析报告...", self)
        act_export_rework_lessons.triggered.connect(self._export_rework_lessons_dialog)
        m_tools.addAction(act_export_rework_lessons)

        self.act_task_queue_mgr = QAction("任务队列管理器...", self)
        self.act_task_queue_mgr.setShortcut(QKeySequence("Ctrl+Shift+Q"))
        self.act_task_queue_mgr.triggered.connect(self._open_task_queue_dialog)
        m_tools.addAction(self.act_task_queue_mgr)

        m_tools.addSeparator()

        self.act_switch_sw_tab = QAction("切换到蓝图转 SW 工作台", self)
        self.act_switch_sw_tab.setShortcut(QKeySequence("Ctrl+1"))
        self.act_switch_sw_tab.triggered.connect(lambda: self.workspace_tabs.setCurrentIndex(0))
        m_tools.addAction(self.act_switch_sw_tab)

        self.act_switch_quote_tab = QAction("切换到制造工艺与成本报价", self)
        self.act_switch_quote_tab.setShortcut(QKeySequence("Ctrl+2"))
        self.act_switch_quote_tab.triggered.connect(lambda: self.workspace_tabs.setCurrentIndex(1))
        m_tools.addAction(self.act_switch_quote_tab)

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

    def _build_toolbar(self) -> QToolBar:
        tb = QToolBar("主工具栏", self)
        tb.setObjectName("mainToolBar")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(15, 15))
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.main_toolbar = tb

        # Group 1 — Navigation, Wizard & Import
        self.btn_toggle_project_panel = QPushButton("", tb)
        self.btn_toggle_project_panel.setCheckable(True)
        self.btn_toggle_project_panel.setChecked(self.cfg.show_project_panel)
        self.btn_toggle_project_panel.setIconSize(QSize(15, 15))
        self.btn_toggle_project_panel.setFixedSize(30, 32)
        self.btn_toggle_project_panel.setToolTip("显示 / 隐藏左侧项目导航面板 (Ctrl+B)")
        self.btn_toggle_project_panel.toggled.connect(self._set_project_panel_visible)
        tb.addWidget(self.btn_toggle_project_panel)

        self.btn_workspace_wizard = QPushButton("", tb)
        self.btn_workspace_wizard.setIconSize(QSize(15, 15))
        self.btn_workspace_wizard.setFixedSize(30, 32)
        self.btn_workspace_wizard.setToolTip("打开工作区与导入向导：选择项目包模式或临时目录模式")
        self.btn_workspace_wizard.clicked.connect(self.open_workspace_wizard)
        tb.addWidget(self.btn_workspace_wizard)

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
        self.btn_import_menu.setText("临时导入")
        self.btn_import_menu.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_import_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_import_menu.setIconSize(QSize(14, 14))
        self.btn_import_menu.setMenu(import_menu)
        self.btn_import_menu.setToolTip("点击临时导入图纸（原图保留原地不复制，仅写 .bp2sw_folder.json 缓存）")
        self.btn_import_menu.setFixedHeight(32)
        self.btn_import_menu.clicked.connect(self._import_files)
        tb.addWidget(self.btn_import_menu)

        # Project Package menu ("项目包")
        self.project_menu = QMenu(tb)
        self.act_pkg_new = self.project_menu.addAction(
            "新建设备项目包 (.bp2sw)...",
            lambda _checked=False: self._ui_create_project_package(),
        )
        self.act_pkg_open = self.project_menu.addAction("打开设备项目包 (.bp2sw)...", self._ui_open_project_package)
        self.act_pkg_pack = self.project_menu.addAction("将当前图纸打包为设备项目包 (.bp2sw)...", self._ui_pack_current_to_package)
        self.act_pkg_open_dir = self.project_menu.addAction("打开当前项目包文件夹", self._open_active_package_folder)
        self.project_menu.addSeparator()
        self.act_pkg_export_zip = self.project_menu.addAction("导出项目包压缩档 (.zip)...", self._ui_export_package_zip)
        self.act_pkg_merge = self.project_menu.addAction("导入/合并另一个项目包 (.bp2sw)...", self._ui_merge_project_package)
        self.project_menu.addSeparator()
        self.act_pkg_backup_now = self.project_menu.addAction("立即备份项目数据库", self._ui_backup_package_now)
        self.act_pkg_restore = self.project_menu.addAction("从备份恢复数据库...", self._ui_restore_package_backup)
        self.act_pkg_open_backups = self.project_menu.addAction("打开备份目录", self._open_package_backup_folder)
        self.project_menu.addSeparator()
        self.act_pkg_switch_folder = self.project_menu.addAction("切换回文件夹模式 (目录 .bp2sw_folder.json)", self._ui_switch_to_folder_mode)
        self.project_menu.addSeparator()
        self.act_reconcile_report = self.project_menu.addAction("查看 MD5 与缺失图纸比对报告", self._show_reconciliation_report_dialog)
        self.act_pkg_dedup = self.project_menu.addAction("图纸查重与去重...", self._open_duplicate_check_dialog)

        self.btn_project_menu = QToolButton(tb)
        self.btn_project_menu.setText("项目包")
        self.btn_project_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_project_menu.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_project_menu.setIconSize(QSize(14, 14))
        self.btn_project_menu.setMenu(self.project_menu)
        self.btn_project_menu.setToolTip("管理设备项目包 (.bp2sw) 或文件夹目录清单 (.bp2sw_folder.json)")
        self.btn_project_menu.setFixedHeight(32)
        tb.addWidget(self.btn_project_menu)

        self.btn_file_manager = QPushButton("", tb)
        self.btn_file_manager.setIconSize(QSize(15, 15))
        self.btn_file_manager.setFixedSize(30, 32)
        self.btn_file_manager.setToolTip("打开项目文件/目录同步管理与回收站 (99_回收站_Trash)")
        self.btn_file_manager.clicked.connect(lambda: self._open_file_manager_dialog(initial_tab=0))
        tb.addWidget(self.btn_file_manager)

        tb.addSeparator()

        # Group 2 — Pipeline Execution
        self.btn_analyze_batch = QPushButton("1. 识图 (0)", tb)
        self.btn_analyze_batch.setObjectName("primaryBtn")
        self.btn_analyze_batch.setIconSize(QSize(14, 14))
        self.btn_analyze_batch.setFixedHeight(32)
        self.btn_analyze_batch.setToolTip("对已勾选且包含有效蓝图图片的任务执行 AI 并发识图")
        self.btn_analyze_batch.clicked.connect(self._run_batch_analyze)
        tb.addWidget(self.btn_analyze_batch)

        self.btn_sw_batch = QPushButton("2. SW建模出图 (0)", tb)
        self.btn_sw_batch.setObjectName("successBtn")
        self.btn_sw_batch.setIconSize(QSize(14, 14))
        self.btn_sw_batch.setFixedHeight(32)
        self.btn_sw_batch.setToolTip("将已勾选且已有规格 JSON 的任务依次排入 SolidWorks 建模与出图")
        self.btn_sw_batch.clicked.connect(self._run_batch_sw)
        tb.addWidget(self.btn_sw_batch)

        self.redrw_batch_menu = QMenu(tb)
        self.redrw_batch_menu.aboutToShow.connect(self._refresh_redrw_batch_menu_counts)
        self.act_redrw_only = self.redrw_batch_menu.addAction(
            "仅重出 2D 工程图（复用3D·0 Token）",
            self._run_batch_redraw_only,
        )
        self.redrw_batch_menu.addSeparator()
        self.act_redrw_patch_qa_failed = self.redrw_batch_menu.addAction(
            "局部返工：质检未通过零件 (0)",
            lambda _c=False: self._run_batch_patch_rework(mode="qa_failed"),
        )
        self.act_redrw_patch_checked = self.redrw_batch_menu.addAction(
            "局部返工：已勾选可补修零件 (0)",
            lambda _c=False: self._run_batch_patch_rework(mode="checked"),
        )
        self.redrw_batch_menu.addSeparator()
        self.act_redrw_full_qa_failed = self.redrw_batch_menu.addAction(
            "全局返工：质检未通过零件 (0)",
            lambda _c=False: self._run_batch_full_rework(mode="qa_failed"),
        )
        self.act_redrw_full_checked = self.redrw_batch_menu.addAction(
            "全局返工：已勾选任务 (0)",
            lambda _c=False: self._run_batch_full_rework(mode="checked"),
        )

        self.btn_redrw_batch = QToolButton(tb)
        self.btn_redrw_batch.setText("重出图 (0)")
        self.btn_redrw_batch.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_redrw_batch.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_redrw_batch.setIconSize(QSize(14, 14))
        self.btn_redrw_batch.setFixedHeight(32)
        self.btn_redrw_batch.setMenu(self.redrw_batch_menu)
        self.btn_redrw_batch.setToolTip(
            "复用硬盘已有 .SLDPRT 仅重出 2D 工程图（0 Token）；下拉可按质检未通过或已勾选任务执行局部返工 / 全局返工"
        )
        self.btn_redrw_batch.clicked.connect(self._run_batch_redraw_only)
        tb.addWidget(self.btn_redrw_batch)

        self.qa_batch_menu = QMenu(tb)
        self.qa_batch_menu.aboutToShow.connect(self._refresh_qa_batch_menu_counts)
        self.act_qa_rework_awaiting = self.qa_batch_menu.addAction(
            "仅复检返工待复检零件 (0)",
            lambda _c=False: self._run_rework_only_qa(mode="awaiting"),
        )
        self.act_qa_rework_all = self.qa_batch_menu.addAction(
            "复检全部未通过的返工零件 (0)",
            lambda _c=False: self._run_rework_only_qa(mode="all_reworked_unpassed"),
        )
        self.qa_batch_menu.addSeparator()
        self.act_qa_batch_checked = self.qa_batch_menu.addAction(
            "质检已勾选任务",
            self._run_batch_qa,
        )
        self.qa_batch_menu.addSeparator()
        self.qa_batch_menu.addAction(self.act_qa_3d_only_mode)

        self.btn_qa_batch = QToolButton(tb)
        self.btn_qa_batch.setText("3. 视觉质检 (0)")
        self.btn_qa_batch.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_qa_batch.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_qa_batch.setIconSize(QSize(14, 14))
        self.btn_qa_batch.setFixedHeight(32)
        self.btn_qa_batch.setMenu(self.qa_batch_menu)
        self.btn_qa_batch.setToolTip("对已勾选且已生成工程图预览的任务执行原图 vs 工程图视觉质检；下拉可仅复检返工零件")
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
        self.cb_engine_bar.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cb_engine_bar.setMinimumContentsLength(0)
        self.cb_engine_bar.setFixedHeight(32)
        self.cb_engine_bar.setFixedWidth(116)
        self._engine_keys = list(AI_ENGINES.keys())
        for idx, k in enumerate(self._engine_keys):
            self.cb_engine_bar.addItem(ENGINE_SHORT_LABELS.get(k, k), k)
            self.cb_engine_bar.setItemData(idx, AI_ENGINES[k], Qt.ItemDataRole.ToolTipRole)
        cur_idx = self._engine_keys.index(self.cfg.ai_engine) if self.cfg.ai_engine in self._engine_keys else 0
        self.cb_engine_bar.setCurrentIndex(cur_idx)
        self.cb_engine_bar.setToolTip(AI_ENGINES.get(self.cfg.ai_engine, ""))
        self.cb_engine_bar.currentIndexChanged.connect(self._on_engine_switched)
        tb.addWidget(self.cb_engine_bar)

        self.btn_settings = QPushButton("", tb)
        self.btn_settings.setIconSize(QSize(15, 15))
        self.btn_settings.setFixedSize(30, 32)
        self.btn_settings.setToolTip("打开系统设置 (Ctrl+,)")
        self.btn_settings.clicked.connect(lambda: self._open_settings(tab_index=0))
        tb.addWidget(self.btn_settings)
        return tb

    def _build_ui(self):
        self._build_menu_bar()
        self._build_toolbar()

        central = QWidget(self)
        self.setCentralWidget(central)
        root_vbox = QVBoxLayout(central)
        root_vbox.setContentsMargins(0, 2, 0, 0)
        root_vbox.setSpacing(0)

        self.workspace_tabs = QTabWidget(central)
        self.workspace_tabs.setObjectName("workspaceTabs")
        self.workspace_tabs.setIconSize(QSize(15, 15))
        root_vbox.addWidget(self.workspace_tabs, stretch=1)

        # ---- Top-Level Tab 0: Blueprint-to-SolidWorks Workbench ----
        self.sw_tab_host = QWidget(self.workspace_tabs)
        sw_outer_vbox = QVBoxLayout(self.sw_tab_host)
        sw_outer_vbox.setContentsMargins(0, 0, 0, 0)
        sw_outer_vbox.setSpacing(0)
        sw_outer_vbox.addWidget(self.main_toolbar)

        sw_body = QWidget(self.sw_tab_host)
        main_vbox = QVBoxLayout(sw_body)
        main_vbox.setContentsMargins(8, 6, 8, 4)
        main_vbox.setSpacing(6)
        sw_outer_vbox.addWidget(sw_body, stretch=1)

        # ---- Persistent Workspace Mode Banner ----
        self.workspace_banner = QFrame()
        self.workspace_banner.setObjectName("workspaceBanner")
        self.workspace_banner.setProperty("mode", "folder")
        banner_row = QHBoxLayout(self.workspace_banner)
        banner_row.setContentsMargins(10, 5, 10, 5)
        banner_row.setSpacing(10)

        self.lbl_banner_pill = QLabel("临时/目录模式")
        self.lbl_banner_pill.setObjectName("modePill")
        self.lbl_banner_pill.setProperty("mode", "folder")
        banner_row.addWidget(self.lbl_banner_pill)

        self.lbl_banner_title = QLabel("当前未打开项目包")
        self.lbl_banner_title.setObjectName("bannerTitle")
        banner_row.addWidget(self.lbl_banner_title)

        self.lbl_banner_desc = QLabel("")
        self.lbl_banner_desc.setObjectName("bannerDesc")
        self.lbl_banner_desc.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        banner_row.addWidget(self.lbl_banner_desc, stretch=1)

        self.btn_banner_refresh = QPushButton("刷新")
        self.btn_banner_refresh.setFixedHeight(26)
        self.btn_banner_refresh.setIconSize(QSize(14, 14))
        self.btn_banner_refresh.setToolTip(
            "重新读取磁盘项目状态、同步输出文件并刷新 3D/工程图预览缓存 (F5)；队列运行中时仅安全刷新预览与非运行任务"
        )
        self.btn_banner_refresh.clicked.connect(self._refresh_workspace)
        banner_row.addWidget(self.btn_banner_refresh)

        self.btn_banner_primary = QPushButton("打包为项目包")
        self.btn_banner_primary.setFixedHeight(26)
        self.btn_banner_primary.setIconSize(QSize(14, 14))
        self.btn_banner_primary.clicked.connect(self._on_banner_primary_clicked)
        banner_row.addWidget(self.btn_banner_primary)

        self.btn_banner_switch = QPushButton("工作区向导")
        self.btn_banner_switch.setFixedHeight(26)
        self.btn_banner_switch.setIconSize(QSize(14, 14))
        self.btn_banner_switch.clicked.connect(self._on_banner_switch_clicked)
        banner_row.addWidget(self.btn_banner_switch)
        main_vbox.addWidget(self.workspace_banner)

        # ---- Main 4-Pane Horizontal Splitter + Bottom Log Vertical Splitter ----
        self.v_split = QSplitter(Qt.Orientation.Vertical)
        self.h_split = QSplitter(Qt.Orientation.Horizontal)
        h_split = self.h_split

        # === PANE 0: Collapsible Left Project Explorer Panel ===
        self.project_panel = ProjectExplorerPanel(palette=self._theme_palette)
        self.project_panel.filter_changed.connect(self._on_project_panel_filter_changed)
        self.project_panel.wizard_requested.connect(self.open_workspace_wizard)
        self.project_panel.import_requested.connect(self._import_files)
        self.project_panel.import_folder_requested.connect(self._import_folder)
        self.project_panel.open_path_requested.connect(self._open_path_external)
        self.project_panel.open_recent_package_requested.connect(self._ui_open_recent_package)
        self.project_panel.pack_to_package_requested.connect(self._ui_pack_current_to_package)
        self.project_panel.backup_now_requested.connect(self._ui_backup_package_now)
        self.project_panel.switch_to_folder_mode_requested.connect(self._ui_switch_to_folder_mode)
        self.project_panel.open_file_manager_requested.connect(self._open_file_manager_dialog)
        self.project_panel.create_folder_requested.connect(self._ui_create_source_folder)
        self.project_panel.rename_folder_requested.connect(self._ui_rename_source_folder)
        self.project_panel.move_folder_requested.connect(self._ui_move_source_folder)
        self.project_panel.trash_folder_requested.connect(self._ui_trash_source_folder)
        self.project_panel.setMinimumWidth(200)
        self.project_panel.set_mode_pill_visible(False)
        h_split.addWidget(self.project_panel)

        # === PANE 1: Task Queue Table ===
        left_panel = QWidget()
        left_panel.setMinimumWidth(220)
        left_vbox = QVBoxLayout(left_panel)
        left_vbox.setContentsMargins(0, 0, 0, 0)
        left_vbox.setSpacing(6)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(5)
        self.ed_search = QLineEdit()
        self.ed_search.setMinimumWidth(0)
        self.ed_search.setPlaceholderText("搜索图号 / 名称...")
        self.ed_search.textChanged.connect(self._apply_table_filter)

        self.lbl_sel_count = QLabel("已选 0/0")
        self.lbl_sel_count.setObjectName("selectionBadge")

        filter_row.addWidget(self.ed_search, stretch=1)
        filter_row.addWidget(self.lbl_sel_count)
        left_vbox.addLayout(filter_row)

        action_filter_row = QHBoxLayout()
        action_filter_row.setSpacing(5)

        self.group_filter_bar = QWidget()
        group_row = QHBoxLayout(self.group_filter_bar)
        group_row.setContentsMargins(0, 0, 0, 0)
        group_row.setSpacing(5)
        lbl_group_cap = QLabel("分组")
        lbl_group_cap.setObjectName("mutedLabel")
        self.cb_group_filter = QComboBox()
        self.cb_group_filter.setMinimumWidth(0)
        self.cb_group_filter.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.cb_group_filter.setMinimumContentsLength(6)
        self.cb_group_filter.setFixedHeight(26)
        self.cb_group_filter.currentIndexChanged.connect(self._apply_table_filter)
        group_row.addWidget(lbl_group_cap)
        group_row.addWidget(self.cb_group_filter, stretch=1)
        self.group_filter_bar.setVisible(False)
        action_filter_row.addWidget(self.group_filter_bar, stretch=1)

        self._group_row_spacer = QWidget()
        self._group_row_spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        action_filter_row.addWidget(self._group_row_spacer, stretch=1)

        sel_menu = QMenu(self)
        self._populate_selection_menu(sel_menu)
        self.btn_select_menu = QPushButton("选择")
        self.btn_select_menu.setIconSize(QSize(14, 14))
        self.btn_select_menu.setFixedHeight(26)
        self.btn_select_menu.setMenu(sel_menu)

        self.btn_remove_task = QPushButton("移除")
        self.btn_remove_task.setIconSize(QSize(14, 14))
        self.btn_remove_task.setFixedHeight(26)
        self.btn_remove_task.setToolTip("从列表中移除当前选中任务 (Del)")
        self.btn_remove_task.clicked.connect(self._remove_selected_task)

        self.btn_filter_active = QPushButton("进行中")
        self.btn_filter_active.setCheckable(True)
        self.btn_filter_active.setFixedHeight(26)
        self.btn_filter_active.setToolTip("仅显示正在运行或排队中的任务")
        self.btn_filter_active.toggled.connect(self._apply_table_filter)

        action_filter_row.addWidget(self.btn_filter_active)
        action_filter_row.addWidget(self.btn_select_menu)
        action_filter_row.addWidget(self.btn_remove_task)
        left_vbox.addLayout(action_filter_row)

        self.tbl = QTableWidget(0, 9)
        self.tbl.setHorizontalHeaderLabels(
            ["选", "图号", "名称", "识图", "SW建模", "质检", "质量评分", "重量偏差", "分组/标记"]
        )
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl.customContextMenuRequested.connect(self._show_table_context_menu)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionsClickable(True)
        hdr.sectionClicked.connect(self._on_table_header_clicked)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tbl.setColumnWidth(0, 28)
        for col, w in (
            (1, 64),
            (2, 82),
            (3, 78),
            (4, 58),
            (5, 56),
            (6, 118),
            (7, 66),
            (8, 108),
        ):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.tbl.setColumnWidth(col, w)
        self.tbl.itemSelectionChanged.connect(self._on_row_selected)
        self.tbl.itemChanged.connect(self._on_table_item_changed)
        self.tbl.cellDoubleClicked.connect(self._on_table_cell_double_clicked)
        self._del_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.tbl)
        self._del_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._del_shortcut.activated.connect(self._remove_selected_task)
        self._space_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self.tbl)
        self._space_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._space_shortcut.activated.connect(self._toggle_selected_rows_check)
        left_vbox.addWidget(self.tbl, stretch=1)
        h_split.addWidget(left_panel)

        # === CENTER PANE: Multi-Tab Visual Preview ===
        self.center_tabs = QTabWidget()
        self.center_tabs.setObjectName("centerTabs")
        self.center_tabs.setIconSize(QSize(14, 14))

        self.viewer_orig = ImageViewerWidget(
            allow_rotate=True,
            empty_hint="选择图纸预览",
            palette=self._theme_palette,
        )
        self.viewer_orig.rotation_changed.connect(self._on_manual_rotation)
        self.center_tabs.addTab(self.viewer_orig, "原始蓝图")

        tab_3d = QWidget()
        v3d = QVBoxLayout(tab_3d)
        v3d.setContentsMargins(0, 0, 0, 0)
        v3d.setSpacing(2)
        bar_3d = QHBoxLayout()
        bar_3d.setContentsMargins(6, 4, 6, 0)
        bar_3d.setSpacing(6)
        self.btn_3d_front = QPushButton("正面 3D")
        self.btn_3d_front.setCheckable(True)
        self.btn_3d_front.setChecked(True)
        self.btn_3d_front.setFixedHeight(24)
        self.btn_3d_front.clicked.connect(lambda: self._set_3d_preview_side(False))
        self.btn_3d_back = QPushButton("背面 3D")
        self.btn_3d_back.setCheckable(True)
        self.btn_3d_back.setChecked(False)
        self.btn_3d_back.setEnabled(False)
        self.btn_3d_back.setFixedHeight(24)
        self.btn_3d_back.setToolTip("切换到 3D 实体背面视角预览图（需完成建模并生成背面图）")
        self.btn_3d_back.clicked.connect(lambda: self._set_3d_preview_side(True))
        bar_3d.addWidget(self.btn_3d_front)
        bar_3d.addWidget(self.btn_3d_back)
        bar_3d.addStretch(1)
        v3d.addLayout(bar_3d)
        self.viewer_3d = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="暂无 3D 预览",
            palette=self._theme_palette,
        )
        v3d.addWidget(self.viewer_3d, stretch=1)
        self.center_tabs.addTab(tab_3d, "3D 预览")

        self.viewer_drw = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="暂无工程图预览",
            palette=self._theme_palette,
        )
        self.center_tabs.addTab(self.viewer_drw, "工程图")

        tab_cmp = QWidget()
        vcmp = QVBoxLayout(tab_cmp)
        vcmp.setContentsMargins(4, 4, 4, 4)
        cmp_split = QSplitter(Qt.Orientation.Horizontal)
        self.viewer_cmp_left = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="原蓝图（可框选缺陷）",
            palette=self._theme_palette,
            allow_draw_box=True,
        )
        self.viewer_cmp_right = ImageViewerWidget(
            allow_rotate=False,
            empty_hint="SW 工程图",
            palette=self._theme_palette,
        )
        self.viewer_cmp_left.box_drawn.connect(self._on_manual_defect_box_drawn)
        self.viewer_cmp_left.marker_clicked.connect(self._on_cmp_marker_clicked)
        self.viewer_cmp_right.marker_clicked.connect(self._on_cmp_marker_clicked)
        cmp_split.addWidget(self.viewer_cmp_left)
        cmp_split.addWidget(self.viewer_cmp_right)
        vcmp.addWidget(cmp_split, stretch=3)
        rework_bar = QHBoxLayout()
        rework_bar.setContentsMargins(0, 2, 0, 2)
        rework_bar.setSpacing(6)
        self.lbl_rework_info = QLabel("未选择任务")
        self.lbl_rework_info.setObjectName("mutedLabel")
        rework_bar.addWidget(self.lbl_rework_info, stretch=1)
        self.btn_qa_detail = QPushButton("展开评分详情...")
        self.btn_qa_detail.setFixedHeight(26)
        self.btn_qa_detail.setEnabled(False)
        self.btn_qa_detail.setToolTip("打开视觉质检与 3D/2D 质量评分详情窗口")
        self.btn_qa_detail.clicked.connect(self._open_current_qa_detail_dialog)
        self.btn_patch_rework = QPushButton("局部补修")
        self.btn_patch_rework.setObjectName("primaryBtn")
        self.btn_patch_rework.setFixedHeight(26)
        self.btn_patch_rework.setEnabled(False)
        self.btn_patch_rework.setToolTip("冻结已验证正常特征，仅针对勾选或红框缺陷执行局部增量补丁")
        self.btn_patch_rework.clicked.connect(self._run_single_patch_rework)
        self.btn_rollback_patch = QPushButton("回滚补丁")
        self.btn_rollback_patch.setFixedHeight(26)
        self.btn_rollback_patch.setVisible(False)
        self.btn_rollback_patch.setEnabled(False)
        self.btn_rollback_patch.setToolTip("撤销最近一次局部补丁，恢复补修前的 3D 模型、工程图与脚本")
        self.btn_rollback_patch.clicked.connect(self._rollback_current_patch)
        self.btn_rework_one = QPushButton("全量返工")
        self.btn_rework_one.setFixedHeight(26)
        self.btn_rework_one.setEnabled(False)
        self.btn_rework_one.setToolTip("重新 AI 识图并全量重建 3D 模型与 2D 工程图")
        self.btn_rework_one.clicked.connect(self._run_single_rework)
        self.btn_mark_qa_pass = QPushButton("标记质检通过")
        self.btn_mark_qa_pass.setFixedHeight(26)
        self.btn_mark_qa_pass.setEnabled(False)
        self.btn_mark_qa_pass.setToolTip("人工复核确认无误后，手动将该图纸标记为通过")
        self.btn_mark_qa_pass.clicked.connect(self._mark_qa_passed_manually)
        rework_bar.addWidget(self.btn_qa_detail)
        rework_bar.addWidget(self.btn_patch_rework)
        rework_bar.addWidget(self.btn_rollback_patch)
        rework_bar.addWidget(self.btn_rework_one)
        rework_bar.addWidget(self.btn_mark_qa_pass)
        vcmp.addLayout(rework_bar)

        self.qa_bottom_tabs = QTabWidget()
        self.qa_bottom_tabs.setMaximumHeight(145)

        tab_qa_issues = QWidget()
        v_qai = QVBoxLayout(tab_qa_issues)
        v_qai.setContentsMargins(2, 2, 2, 2)
        v_qai.setSpacing(3)
        self.list_qa_issues = QListWidget()
        self.list_qa_issues.itemClicked.connect(self._on_qa_issue_list_clicked)
        v_qai.addWidget(self.list_qa_issues, stretch=1)

        strip_manual = QHBoxLayout()
        strip_manual.setContentsMargins(0, 0, 0, 0)
        strip_manual.setSpacing(6)
        self.btn_del_manual_issue = QPushButton("删除选中手动标记")
        self.btn_del_manual_issue.setFixedHeight(22)
        self.btn_del_manual_issue.clicked.connect(self._delete_selected_manual_issue)
        self.btn_clear_manual_issues = QPushButton("清除全部手动标记")
        self.btn_clear_manual_issues.setFixedHeight(22)
        self.btn_clear_manual_issues.clicked.connect(self._clear_all_manual_issues)
        strip_manual.addWidget(self.btn_del_manual_issue)
        strip_manual.addWidget(self.btn_clear_manual_issues)
        strip_manual.addStretch(1)
        v_qai.addLayout(strip_manual)
        self.qa_bottom_tabs.addTab(tab_qa_issues, "缺陷标记")

        self.txt_qa_report = QPlainTextEdit()
        self.txt_qa_report.setReadOnly(True)
        self.txt_qa_report.setPlaceholderText("视觉质检比对结果将显示在这里...")
        self.qa_bottom_tabs.addTab(self.txt_qa_report, "质检原文")
        vcmp.addWidget(self.qa_bottom_tabs, stretch=1)
        self.center_tabs.addTab(tab_cmp, "质检对照")
        self.center_tabs.currentChanged.connect(self._on_center_tab_changed)

        self.center_tabs.setMinimumWidth(240)
        h_split.addWidget(self.center_tabs)

        # === RIGHT PANE: Structured Spec Inspector & Single-Item Actions ===
        right_panel = QWidget()
        right_panel.setMinimumWidth(220)
        right_vbox = QVBoxLayout(right_panel)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(6)

        grp_info = QGroupBox("当前零件摘要与物理校验")
        grp_info.setMinimumHeight(140)
        info_v = QVBoxLayout(grp_info)
        info_v.setContentsMargins(8, 6, 8, 6)
        info_v.setSpacing(6)
        self.lbl_summary = QLabel("未选择任务")
        self.lbl_summary.setObjectName("summaryLabel")
        self.lbl_summary.setWordWrap(True)
        info_v.addWidget(self.lbl_summary)

        chip_row_files = QGridLayout()
        chip_row_files.setHorizontalSpacing(5)
        chip_row_files.setVerticalSpacing(4)
        self.artifact_chips: Dict[str, QPushButton] = {}
        file_chip_defs = (
            ("sldprt", "SLDPRT"),
            ("step", "STEP"),
            ("slddrw", "SLDDRW"),
            ("pdf", "PDF"),
            ("dwg", "DWG"),
        )
        for idx, (key, label) in enumerate(file_chip_defs):
            chip = QPushButton(label)
            chip.setObjectName("artifactChip")
            chip.setFixedHeight(24)
            chip.setMinimumWidth(0)
            chip.setEnabled(False)
            chip.clicked.connect(lambda _checked=False, k=key: self._open_current_artifact(k))
            self.artifact_chips[key] = chip
            chip_row_files.addWidget(chip, idx // 3, idx % 3)

        self.btn_chip_dir = QPushButton("目录")
        self.btn_chip_dir.setObjectName("artifactChip")
        self.btn_chip_dir.setIconSize(QSize(13, 13))
        self.btn_chip_dir.setFixedHeight(24)
        self.btn_chip_dir.setMinimumWidth(0)
        self.btn_chip_dir.setToolTip("打开输出目录")
        self.btn_chip_dir.clicked.connect(self._open_output_folder)
        chip_row_files.addWidget(self.btn_chip_dir, 1, 2)
        for col in range(3):
            chip_row_files.setColumnStretch(col, 1)
        info_v.addLayout(chip_row_files)

        chip_row_meta = QHBoxLayout()
        chip_row_meta.setSpacing(5)
        self.btn_quick_group = QPushButton("设分组")
        self.btn_quick_group.setObjectName("artifactChip")
        self.btn_quick_group.setFixedHeight(24)
        self.btn_quick_group.setMinimumWidth(0)
        self.btn_quick_group.setEnabled(False)
        self.btn_quick_group.setToolTip("设置当前零件的自定义分组")
        self.btn_quick_group.clicked.connect(self._prompt_set_custom_group_for_current)
        chip_row_meta.addWidget(self.btn_quick_group)

        self.btn_quick_tags = QPushButton("改标签")
        self.btn_quick_tags.setObjectName("artifactChip")
        self.btn_quick_tags.setFixedHeight(24)
        self.btn_quick_tags.setMinimumWidth(0)
        self.btn_quick_tags.setEnabled(False)
        self.btn_quick_tags.setToolTip("管理当前零件的文档标记 / 标签")
        self.btn_quick_tags.clicked.connect(self._prompt_edit_tags_for_current)
        chip_row_meta.addWidget(self.btn_quick_tags)

        self.btn_quick_qa_detail = QPushButton("质检详情")
        self.btn_quick_qa_detail.setObjectName("artifactChip")
        self.btn_quick_qa_detail.setFixedHeight(24)
        self.btn_quick_qa_detail.setMinimumWidth(0)
        self.btn_quick_qa_detail.setEnabled(False)
        self.btn_quick_qa_detail.setToolTip("打开视觉质检与 3D/2D 质量评分详情窗口")
        self.btn_quick_qa_detail.clicked.connect(self._open_current_qa_detail_dialog)
        chip_row_meta.addWidget(self.btn_quick_qa_detail)

        chip_row_meta.addStretch(1)
        info_v.addLayout(chip_row_meta)
        self.chip_row_files = chip_row_files
        self.chip_row_meta = chip_row_meta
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
        self.btn_one_qa = QPushButton("单张质检")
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

        h_split.setSizes([205, 330, 420, 305])
        self._set_project_panel_visible(self.cfg.show_project_panel, save=False)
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

        self.btn_queue_mgr = QPushButton("任务队列")
        self.btn_queue_mgr.setIconSize(QSize(14, 14))
        self.btn_queue_mgr.setFixedHeight(26)
        self.btn_queue_mgr.setToolTip("打开统一任务队列管理器（Ctrl+Shift+Q）")
        self.btn_queue_mgr.clicked.connect(self._open_task_queue_dialog)
        prog_row.addWidget(self.btn_queue_mgr)

        self.btn_pause_queue = QPushButton("暂停队列")
        self.btn_pause_queue.setIconSize(QSize(14, 14))
        self.btn_pause_queue.setFixedHeight(26)
        self.btn_pause_queue.setEnabled(False)
        self.btn_pause_queue.setToolTip("暂停或恢复等待队列派发（不会中断运行中的任务）")
        self.btn_pause_queue.clicked.connect(self._toggle_queue_pause)
        prog_row.addWidget(self.btn_pause_queue)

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
        self.log_box.setMaximumBlockCount(3000)
        log_v.addWidget(self.log_box, stretch=1)

        self.v_split.addWidget(self.log_panel)
        self.v_split.setSizes([635, self._last_log_height])
        main_vbox.addWidget(self.v_split, stretch=1)

        self.workspace_tabs.addTab(self.sw_tab_host, "1. 蓝图识图与 SW 生成")

        # ---- Top-Level Tab 1: Manufacturing Process & Cost Quote Workbench (Lazy) ----
        self.quote_tab_host = QWidget(self.workspace_tabs)
        quote_vbox = QVBoxLayout(self.quote_tab_host)
        quote_vbox.setContentsMargins(0, 0, 0, 0)
        quote_vbox.setSpacing(0)

        self.quote_sync_bar = QFrame(self.quote_tab_host)
        self.quote_sync_bar.setObjectName("quoteSyncBar")
        sync_row = QHBoxLayout(self.quote_sync_bar)
        if self.embedded_in_shell:
            sync_row.setContentsMargins(8, 3, 8, 3)
            sync_row.setSpacing(6)
        else:
            sync_row.setContentsMargins(10, 6, 10, 6)
            sync_row.setSpacing(8)

        self.lbl_quote_sync_status = QLabel("已关联工作区 | 报价归档：04_工艺与报价_Cost")
        self.lbl_quote_sync_status.setObjectName("quoteSyncStatus")
        self.lbl_quote_sync_status.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        sync_row.addWidget(self.lbl_quote_sync_status, stretch=1)

        self.chk_auto_sync_quote = QCheckBox("切页自动同步已识图零件")
        self.chk_auto_sync_quote.setChecked(False)
        self.chk_auto_sync_quote.setToolTip(
            "默认关闭：仅在点击按钮或勾选后自动将已识图零件同步到工艺/报价工作台，避免未识图零件产生占位估算"
        )
        sync_row.addWidget(self.chk_auto_sync_quote)

        self.btn_sync_to_quote = QPushButton("同步已识图零件生成工艺 (0)")
        self.btn_sync_to_quote.setObjectName("" if self.embedded_in_shell else "primaryBtn")
        self.btn_sync_to_quote.setFixedHeight(26 if self.embedded_in_shell else 28)
        self.btn_sync_to_quote.setIconSize(QSize(14, 14))
        self.btn_sync_to_quote.setToolTip("将蓝图转 SW 工作台中已识图完成的零件规格与实测质量同步到制造工艺与成本报价工作台")
        self.btn_sync_to_quote.clicked.connect(self.sync_tasks_to_quote_workspace)
        sync_row.addWidget(self.btn_sync_to_quote)

        self.btn_back_to_sw = QPushButton("返回 SW 建模工作台")
        self.btn_back_to_sw.setFixedHeight(28)
        self.btn_back_to_sw.setIconSize(QSize(14, 14))
        self.btn_back_to_sw.setToolTip("切换回 1. 蓝图识图与 SW 生成工作台 (Ctrl+1)")
        self.btn_back_to_sw.clicked.connect(lambda: self.workspace_tabs.setCurrentIndex(0))
        if self.embedded_in_shell:
            self.btn_back_to_sw.setVisible(False)
        sync_row.addWidget(self.btn_back_to_sw)

        quote_vbox.addWidget(self.quote_sync_bar)

        self.quote_workbench_container = QWidget(self.quote_tab_host)
        self.quote_workbench_layout = QVBoxLayout(self.quote_workbench_container)
        self.quote_workbench_layout.setContentsMargins(0, 0, 0, 0)
        self.quote_workbench_layout.setSpacing(0)
        quote_vbox.addWidget(self.quote_workbench_container, stretch=1)

        self.workspace_tabs.addTab(self.quote_tab_host, "2. 制造工艺与成本报价")
        if self.embedded_in_shell:
            self.workspace_tabs.tabBar().setVisible(False)
            self.workspace_tabs.setDocumentMode(True)
        self.workspace_tabs.currentChanged.connect(self._on_workspace_tab_changed)

        # ---- Streamlined Honest Status Bar ----
        sb = QStatusBar(self)
        self.setStatusBar(sb)

        self.btn_sw_status = QPushButton(self._initial_sw_status_text())
        self.btn_sw_status.setObjectName("statusFlatBtn")
        self.btn_sw_status.setIconSize(QSize(14, 14))
        self.btn_sw_status.setFixedHeight(24)
        self._update_sw_status_tooltip()
        self.btn_sw_status.clicked.connect(self._on_sw_status_clicked)

        self.lbl_bridge_status = QLabel("Antigravity 桥接监听中")
        self.lbl_bridge_status.setObjectName("bridgeStatus")

        self.btn_output_cfg = QPushButton("")
        self.btn_output_cfg.setObjectName("statusFlatBtn")
        self.btn_output_cfg.setIconSize(QSize(14, 14))
        self.btn_output_cfg.setFixedHeight(24)
        self.btn_output_cfg.clicked.connect(lambda: self._open_settings(tab_index=2))

        self.btn_project_mode = QPushButton("文件夹模式: .bp2sw_folder.json")
        self.btn_project_mode.setObjectName("statusFlatBtn")
        self.btn_project_mode.setIconSize(QSize(14, 14))
        self.btn_project_mode.setFixedHeight(24)
        self.btn_project_mode.clicked.connect(self._popup_project_menu_from_status)

        self.lbl_token_stats = QLabel("Token: 0")
        self.lbl_token_stats.setObjectName("mutedLabel")
        self.lbl_token_stats.setToolTip("本批次累计 AI Token 消耗与耗时统计（悬停查看明细）")

        self.lbl_stats = QLabel("总计 0 | 识图 0 | SW 0 | 质检 0")
        self.lbl_stats.setObjectName("mutedLabel")

        self.lbl_quote_status_unified = QLabel("")
        self.lbl_quote_status_unified.setObjectName("mutedLabel")
        self.lbl_quote_status_unified.setMaximumWidth(360)
        self.lbl_quote_status_unified.setVisible(False)

        self.btn_version = QPushButton(f"v{APP_VERSION}")
        self.btn_version.setObjectName("statusFlatBtn")
        self.btn_version.setIconSize(QSize(14, 14))
        self.btn_version.setFixedHeight(24)
        self.btn_version.setToolTip("检查 GitHub Releases 最新版本并支持一键自动更新")
        self.btn_version.clicked.connect(lambda: self._check_for_updates(silent=False))
        self._refresh_engine_label()
        self._refresh_project_mode_ui(refresh_panel=False)

        sb.addWidget(self.btn_sw_status)
        sb.addWidget(self.lbl_bridge_status)
        sb.addWidget(self.btn_project_mode)
        sb.addWidget(self.btn_output_cfg)
        sb.addPermanentWidget(self.lbl_quote_status_unified)
        sb.addPermanentWidget(self.lbl_token_stats)
        sb.addPermanentWidget(self.lbl_stats)
        sb.addPermanentWidget(self.btn_version)

    def _refresh_theme_icons(self):
        p = self._theme_palette
        fg = p.text_secondary
        dis = p.text_disabled
        white = "#ffffff"

        if hasattr(self, "menu_theme"):
            self.menu_theme.setIcon(make_icon("palette", fg, disabled_color=dis, size=14))
        if hasattr(self, "act_refresh_workspace"):
            self.act_refresh_workspace.setIcon(make_icon("refresh", fg, disabled_color=dis, size=14))
        if hasattr(self, "btn_banner_refresh"):
            self.btn_banner_refresh.setIcon(make_icon("refresh", fg, disabled_color=dis, size=14))

        if hasattr(self, "workspace_tabs"):
            self.workspace_tabs.setTabIcon(0, make_icon("cube", fg, disabled_color=dis, size=15))
            self.workspace_tabs.setTabIcon(1, make_icon("list-checks", fg, disabled_color=dis, size=15))
        if hasattr(self, "btn_sync_to_quote"):
            sync_icon_fg = fg if self.embedded_in_shell else white
            self.btn_sync_to_quote.setIcon(make_icon("export", sync_icon_fg, disabled_color=dis, size=14))
        if hasattr(self, "btn_back_to_sw"):
            self.btn_back_to_sw.setIcon(make_icon("cube", fg, disabled_color=dis, size=14))

        self.btn_toggle_project_panel.setIcon(make_icon("sidebar", fg, disabled_color=dis, size=15))
        self.btn_workspace_wizard.setIcon(make_icon("compass", fg, disabled_color=dis, size=15))
        self.btn_import_menu.setIcon(make_icon("import", fg, disabled_color=dis, size=15))
        self.btn_project_menu.setIcon(make_icon("database", fg, disabled_color=dis, size=15))
        if hasattr(self, "btn_file_manager"):
            self.btn_file_manager.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=15))
        self.btn_analyze_batch.setIcon(make_icon("scan", white, disabled_color=dis, size=15))
        self.btn_sw_batch.setIcon(make_icon("cube", white, disabled_color=dis, size=15))
        self.btn_redrw_batch.setIcon(make_icon("drawing", fg, disabled_color=dis, size=15))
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
        if hasattr(self, "btn_queue_mgr") and shiboken6.isValid(self.btn_queue_mgr):
            self.btn_queue_mgr.setIcon(make_icon("layers", fg, disabled_color=dis, size=14))
        if hasattr(self, "btn_pause_queue") and shiboken6.isValid(self.btn_pause_queue):
            pq_icon = "play" if self._is_any_queue_paused() else "pause"
            self.btn_pause_queue.setIcon(make_icon(pq_icon, fg, disabled_color=dis, size=14))
        self.btn_stop.setIcon(make_icon("stop", white, disabled_color=dis, size=14))

        sw_dot_color = p.sw_idle if self._sw_state is None else (p.sw_ok if self._sw_state else p.sw_err)
        self.btn_sw_status.setIcon(make_icon("dot", sw_dot_color, size=14))
        self.btn_output_cfg.setIcon(make_icon("export", fg, disabled_color=dis, size=14))
        mode_icon = "database" if self._active_package is not None else "folder"
        self.btn_project_mode.setIcon(make_icon(mode_icon, fg, disabled_color=dis, size=14))

        if self._latest_update_info is not None:
            self.btn_version.setIcon(make_icon("download", white, disabled_color=dis, size=14))
        else:
            self.btn_version.setIcon(QIcon())

    def _save_cfg(self) -> None:
        if self.embedded_in_shell:
            self.cfg.save_preserving_shell_session()
        else:
            self.cfg.save()

    def _reset_project_cancel_for_new_run(self) -> None:
        if not self.embedded_in_shell:
            AntigravityCLIAgent.reset_cancel()
            CodexCLIAgent.reset_cancel()
        if self._project_cancel_event.is_set():
            self._project_cancel_event = threading.Event()

    def sync_theme(self, theme_id: str) -> None:
        """Apply a theme synced from MultiProjectShellWindow without re-emitting theme_changed."""
        self._apply_theme(theme_id, save=False, emit_signal=False)

    def _apply_theme(self, theme_id: str, save: bool = True, emit_signal: bool = True):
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

        if hasattr(self, "project_panel"):
            self.project_panel.apply_theme(palette)

        if self._queue_dialog is not None and shiboken6.isValid(self._queue_dialog):
            self._queue_dialog.apply_theme(palette)

        if self.quote_workbench is not None:
            self.quote_workbench.apply_embedded_theme(palette.id)

        self._refresh_theme_icons()
        self._refresh_project_mode_ui(refresh_panel=False)
        self._set_activity_running_style(self._activity_running)
        self._rebuild_table(refresh_fs=False)

        if save:
            self._save_cfg()
            self.log(f"已切换界面主题：{palette.label}")
        if emit_signal:
            self.theme_changed.emit(palette.id)

    def _set_activity_running_style(self, running: bool):
        changed = (
            self._activity_running != running
            or self.lbl_activity.property("running") != ("true" if running else "false")
        )
        self._activity_running = running
        if changed:
            self.lbl_activity.setProperty("running", "true" if running else "false")
            self.lbl_activity.style().unpolish(self.lbl_activity)
            self.lbl_activity.style().polish(self.lbl_activity)

    def _set_activity_slow_style(self, slow: bool):
        want = "true" if slow else "false"
        changed = self._activity_slow != slow or self.lbl_activity.property("slow") != want
        self._activity_slow = slow
        if changed:
            self.lbl_activity.setProperty("slow", want)
            self.lbl_activity.style().unpolish(self.lbl_activity)
            self.lbl_activity.style().polish(self.lbl_activity)

    def _record_batch_progress(self, outcome: str) -> None:
        now = time.time()
        if not self._batch_was_active:
            return
        self._batch_completed_count += 1
        self._batch_last_progress_at = now
        if outcome == "ok":
            self._batch_ok_count += 1
        elif outcome == "fail":
            self._batch_fail_count += 1
        elif outcome == "skip":
            self._batch_skip_count += 1

    def _compute_active_stage_state(self) -> Tuple[str, Dict[str, bool], int]:
        flags: Dict[str, bool] = {"ai": False, "sw": False, "redrw": False, "qa": False}
        queued_total = 0

        sw_model_tids: Set[str] = set()
        sw_redrw_tids: Set[str] = set()
        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)):
            try:
                sw_rows = self.sw_worker.list_queue_snapshot()
            except Exception:
                sw_rows = []
            for row in sw_rows:
                state = str(row.get("state") or "")
                row_tid = str(row.get("task_id") or "")
                if state != "running":
                    queued_total += 1
                if str(row.get("repair_mode") or "") == "reannotate_2d":
                    flags["redrw"] = True
                    if row_tid:
                        sw_redrw_tids.add(row_tid)
                else:
                    flags["sw"] = True
                    if row_tid:
                        sw_model_tids.add(row_tid)

        for kind, tid in self._running_jobs:
            if kind == "ai":
                flags["ai"] = True
            elif kind == "qa":
                flags["qa"] = True
            elif kind == "sw":
                if tid in sw_redrw_tids and tid not in sw_model_tids:
                    flags["redrw"] = True
                else:
                    flags["sw"] = True

        run_q_running, run_q_queued = self._run_queue.counts()
        queued_total += run_q_queued
        try:
            for entry in self._run_queue.snapshot():
                if entry.kind == "ai":
                    flags["ai"] = True
                elif entry.kind == "qa":
                    flags["qa"] = True
        except Exception:
            pass

        stage_parts: List[str] = []
        if flags["ai"]:
            stage_parts.append("识图")
        if flags["sw"]:
            stage_parts.append("SW建模")
        if flags["redrw"]:
            stage_parts.append("仅重出工程图")
        if flags["qa"]:
            stage_parts.append("视觉质检")
        if not stage_parts:
            if any(k == "import" for k, _t in self._running_jobs):
                stage_parts.append("导入解析")
            elif any(k == "archive" for k, _t in self._running_jobs):
                stage_parts.append("归档比对")
        return " + ".join(stage_parts) if stage_parts else "处理中", flags, run_q_running + queued_total

    def _refresh_toolbar_stage_indicators(self, active_flags: Dict[str, bool]) -> None:
        stage_specs = (
            ("ai", "btn_analyze_batch", "当前运行中：AI 并发识图", "当前未运行（队列空闲，不会自动执行识图）"),
            ("sw", "btn_sw_batch", "当前运行中：SolidWorks 建模与出图", "当前未运行（队列空闲，不会自动执行 SW 建模）"),
            ("redrw", "btn_redrw_batch", "当前运行中：仅重出 2D 工程图（下拉可执行局部返工 / 全局返工）", "当前未运行（队列空闲，不会自动执行重出图）；下拉可按质检未通过或已勾选任务执行局部返工 / 全局返工"),
            ("qa", "btn_qa_batch", "当前运行中：视觉质检", "当前未运行（队列空闲，不会自动执行视觉质检）"),
        )
        for key, attr, active_tip, idle_tip in stage_specs:
            btn = getattr(self, attr, None)
            if btn is None or not shiboken6.isValid(btn):
                continue
            is_act = bool(active_flags.get(key, False))
            if self._stage_active_cache.get(key) != is_act:
                self._stage_active_cache[key] = is_act
                btn.setProperty("stageActive", "true" if is_act else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            tip = active_tip if is_act else idle_tip
            if self._stage_tip_cache.get(key) != tip:
                self._stage_tip_cache[key] = tip
                btn.setToolTip(tip)

    def _count_active_or_queued_tasks(self) -> int:
        running_tids = {tid for kind, tid in self._running_jobs if kind not in ("import", "archive")}
        count = 0
        for t in self.tasks:
            if t.task_id in running_tids:
                count += 1
                continue
            if any(
                tok in (s or "")
                for s in (t.analyze_status, t.sw_status, t.qa_status)
                for tok in ACTIVE_STATUS_TOKENS
            ):
                count += 1
        return count

    def _refresh_active_filter_button(self) -> None:
        if not hasattr(self, "btn_filter_active") or not shiboken6.isValid(self.btn_filter_active):
            return
        cnt = self._count_active_or_queued_tasks()
        want = f"进行中 ({cnt})" if cnt > 0 else "进行中"
        if self.btn_filter_active.text() != want:
            self.btn_filter_active.setText(want)

    def _notify_batch_completed(
        self,
        stage_label: str,
        ok_cnt: int,
        fail_cnt: int,
        skip_cnt: int,
        elapsed_sec: float,
    ) -> None:
        elapsed_txt = (
            f"{elapsed_sec / 60.0:.1f}分" if elapsed_sec >= 60.0 else f"{max(0, int(round(elapsed_sec)))}秒"
        )
        parts = [f"成功 {ok_cnt}"]
        if fail_cnt > 0:
            parts.append(f"失败 {fail_cnt}")
        if skip_cnt > 0:
            parts.append(f"跳过 {skip_cnt}")
        summary = f"批量{stage_label or '任务'}已完成：{' / '.join(parts)}，耗时 {elapsed_txt}"
        self.log(f"[批次完成] {summary}")
        try:
            QApplication.alert(self, 3000)
        except Exception:
            pass
        if (
            os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
            and QSystemTrayIcon.isSystemTrayAvailable()
        ):
            try:
                if self._tray_icon is None or not shiboken6.isValid(self._tray_icon):
                    self._tray_icon = QSystemTrayIcon(self.windowIcon(), self)
                    self._tray_icon.setToolTip(APP_NAME)
                if not self._tray_icon.isVisible():
                    self._tray_icon.show()
                self._tray_icon.showMessage(
                    f"{APP_NAME} - 批次完成",
                    summary,
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )
            except Exception as exc:
                logger.debug("System tray notification skipped: %s", exc)

    def _resolve_active_model_label(self, stage_label: str) -> str:
        eng = self.cfg.ai_engine
        eng_name = ENGINE_SHORT_LABELS.get(eng, eng or "未知引擎")
        stage = stage_label or ""
        is_qa = "质检" in stage
        is_script = "脚本" in stage or "SW" in stage
        if eng == "antigravity_cli":
            raw_model = self.cfg.resolve_agy_model(for_script=is_script)
        elif eng == "gemini_api":
            raw_model = (self.cfg.qa_model if is_qa else "") or self.cfg.gemini_model
        elif eng == "openai_api":
            if is_qa:
                raw_model = self.cfg.openai_qa_model or self.cfg.openai_model
            elif is_script:
                raw_model = self.cfg.openai_script_model or self.cfg.openai_model
            else:
                raw_model = self.cfg.openai_model
        elif eng == "codex_cli":
            if is_qa:
                raw_model = self.cfg.codex_qa_model or self.cfg.codex_model
            elif is_script:
                raw_model = self.cfg.codex_script_model or self.cfg.codex_model
            else:
                raw_model = self.cfg.codex_model
        else:
            raw_model = ""
        model_label = (raw_model or "").strip() or "默认模型"
        return f"{eng_name} / {model_label}"

    def _handle_quota_exhausted(
        self,
        stage_label: str,
        task: Optional[TaskRecord],
        err: str,
    ) -> None:
        eng_lbl = self._resolve_active_model_label(stage_label)
        stripped_err = (err or "").strip()
        first_line = stripped_err.splitlines()[0][:180] if stripped_err else "配额受限"
        dno = (task.drawing_number or task.task_id) if task is not None else ""
        target_part = f" {dno}" if dno else ""
        self.log(f"[配额受限] {stage_label}{target_part}（{eng_lbl}）：{first_line}")
        if self._quota_breaker_tripped:
            return
        self._quota_breaker_tripped = True
        done_ok = self._batch_ok_count
        self._quota_paused_banner = f"配额受限已暂停 ({stage_label} · {eng_lbl}) · 请切换模型/引擎或等待重置"
        self._stop_queues(
            reason=f"检测到账号/API 配额已达上限，已自动暂停剩余{stage_label}任务（{eng_lbl}，请切换模型或等待配额重置）",
            preserve_quota_banner=True,
        )
        detail = (
            f"当前阶段：{stage_label}\n"
            f"引擎/模型：{eng_lbl}\n"
            f"本批已完成：{done_ok} 项\n"
            f"错误信息：{first_line}\n\n"
            "已自动暂停剩余队列并保留已有进度，请切换模型/引擎或等待配额重置后继续。"
        )
        try:
            QApplication.alert(self, 5000)
        except Exception:
            pass
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
        if not is_offscreen and QSystemTrayIcon.isSystemTrayAvailable():
            try:
                if self._tray_icon is None or not shiboken6.isValid(self._tray_icon):
                    self._tray_icon = QSystemTrayIcon(self.windowIcon(), self)
                    self._tray_icon.setToolTip(APP_NAME)
                if not self._tray_icon.isVisible():
                    self._tray_icon.show()
                self._tray_icon.showMessage(
                    f"{APP_NAME} - 账号额度受限",
                    detail,
                    QSystemTrayIcon.MessageIcon.Warning,
                    8000,
                )
            except Exception as exc:
                logger.debug("Quota tray notification skipped: %s", exc)
        if not is_offscreen and not self._closing and not self._quota_dialog_open:
            def _show_quota_dialog() -> None:
                if self._closing or not shiboken6.isValid(self) or self._quota_dialog_open:
                    return
                self._quota_dialog_open = True
                try:
                    box = QMessageBox(self)
                    box.setIcon(QMessageBox.Icon.Warning)
                    box.setWindowTitle(f"{APP_NAME} - 账号额度受限")
                    box.setText(f"检测到账号/API 配额受限，已自动暂停剩余{stage_label}任务。")
                    box.setInformativeText(detail)
                    btn_settings = box.addButton("打开设置切换模型/引擎", QMessageBox.ButtonRole.AcceptRole)
                    box.addButton("知道了", QMessageBox.ButtonRole.RejectRole)
                    box.exec()
                    if box.clickedButton() is btn_settings:
                        self._open_settings(tab_index=0)
                finally:
                    self._quota_dialog_open = False

            QTimer.singleShot(0, _show_quota_dialog)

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
            open_path_in_os(path)
        except OSError as e:
            self.log(f"[打开失败] {label} ({path}): {e}")
            QMessageBox.warning(self, "无法打开文件", f"无法打开 {label}：\n{path}\n\n{e}")

    def _export_rework_lessons_dialog(self) -> None:
        out_dir = Path(self.cfg.output_dir)
        json_path = str(out_dir / "rework_lessons_report.json")
        md_path = str(out_dir / "rework_lessons_report.md")
        try:
            report = export_rework_lessons_report(self.tasks, json_path, md_path)
        except OSError as exc:
            self.log(f"[导出返工教训报告失败] {exc}")
            QMessageBox.warning(self, "导出失败", f"无法导出返工失败教训分析报告：{exc}")
            return
        stubborn_cnt = int(report.get("stubborn_task_count") or 0)
        high_freq_cnt = int(report.get("high_freq_task_count") or 0)
        total_fails = int(report.get("total_rework_failures") or 0)
        self.log(
            f"[返工教训报告] 已导出 {stubborn_cnt} 张顽固图纸（高频 >=2 次：{high_freq_cnt} 张，累计 {total_fails} 次）-> {json_path}"
        )
        QMessageBox.information(
            self,
            "返工失败教训报告已导出",
            f"顽固图纸（>= 1 次）：{stubborn_cnt} 张\n"
            f"高频缺陷（>= 2 次）：{high_freq_cnt} 张\n"
            f"累计返工未通过次数：{total_fails} 次\n\n"
            f"JSON：{json_path}\nMarkdown：{md_path}",
        )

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
            self._save_cfg()
            if hasattr(self, "sw_worker"):
                self.sw_worker.update_config(dataclasses.replace(self.cfg))
            self._sync_bridge_timer()
            self._refresh_engine_label()
            self.log(f"已切换识图引擎为：{AI_ENGINES.get(eng, eng)}")

    def _on_auto_chain_toggled(self, checked: bool):
        self.cfg.auto_build_sw_after_analyze = checked
        self._save_cfg()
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
        self._emit_tab_meta()

    def _clear_job_running(self, kind: str, tid: str, *, tick: bool = True):
        self._running_jobs.pop((kind, tid), None)
        if tick:
            self._tick_running_progress()
        self._emit_tab_meta()

    def _has_active_or_queued_jobs(self) -> bool:
        if self._running_jobs:
            return True
        if self._run_queue.counts() != (0, 0):
            return True
        if self._import_worker is not None and self._import_worker.isRunning():
            return True
        if self._archive_worker is not None and self._archive_worker.isRunning():
            return True
        if self._pending_import_batches:
            return True
        for t in self.tasks:
            for status in (t.analyze_status, t.sw_status, t.qa_status):
                if any(tok in status for tok in ACTIVE_STATUS_TOKENS):
                    return True
        return False

    def _refresh_stop_button_state(self):
        if self._closing or not shiboken6.isValid(self):
            return
        if hasattr(self, "btn_stop") and shiboken6.isValid(self.btn_stop):
            self.btn_stop.setEnabled(self._has_active_or_queued_jobs())
        self._refresh_queue_ui()

    def _tick_running_progress(self):
        if self._closing or not shiboken6.isValid(self):
            return
        self._refresh_stop_button_state()
        self._refresh_active_filter_button()
        if not (hasattr(self, "progress_bar") and shiboken6.isValid(self.progress_bar)):
            return
        stage_label, stage_flags, _rq_cnt = self._compute_active_stage_state()
        self._refresh_toolbar_stage_indicators(stage_flags)

        if not self._running_jobs:
            # Check active -> idle transition for batch completion summary & notification
            still_queued = self._run_queue.counts() != (0, 0) or self._is_sw_build_active()
            still_importing = (
                (self._import_worker is not None and self._import_worker.isRunning())
                or (self._archive_worker is not None and self._archive_worker.isRunning())
                or bool(self._pending_import_batches)
            )
            if self._batch_was_active and not still_queued and not still_importing:
                ok_c = self._batch_ok_count
                fail_c = self._batch_fail_count
                skip_c = self._batch_skip_count
                total_proc = ok_c + fail_c + skip_c
                elapsed_s = max(0.0, time.time() - self._batch_run_started_at)
                last_stage = self._batch_last_stage_label
                cancelled = self._batch_cancelled_by_user
                self._batch_was_active = False
                self._batch_completed_count = 0
                self._batch_ok_count = 0
                self._batch_fail_count = 0
                self._batch_skip_count = 0
                self._batch_total_target = 0
                self._batch_last_stage_label = ""
                self._batch_cancelled_by_user = False
                if total_proc >= 2 and not cancelled:
                    self._notify_batch_completed(last_stage, ok_c, fail_c, skip_c, elapsed_s)

            if self.progress_bar.maximum() != 100:
                self.progress_bar.setRange(0, 100)
            total = len(self.tasks)
            sw_done = sum(1 for t in self.tasks if "完成" in t.sw_status)
            pct = int(sw_done / total * 100) if total else 0
            if self._quota_paused_banner:
                self.lbl_activity.setText(self._quota_paused_banner)
                self._set_activity_running_style(False)
                self._set_activity_slow_style(True)
            else:
                self.lbl_activity.setText(f"就绪 · SW 完成 {sw_done}/{total}")
                self._set_activity_running_style(False)
                self._set_activity_slow_style(False)
            self.progress_bar.setFormat("%p%")
            self.progress_bar.setValue(pct)
            return

        now = time.time()
        items = list(self._running_jobs.items())
        work_items = [(k, v) for k, v in items if k[0] not in ("import", "archive")]
        if not self._batch_was_active:
            self._batch_was_active = True
            self._batch_run_started_at = min(t_start for _k, (_s, t_start) in items)
            self._batch_last_progress_at = now
            self._batch_completed_count = 0
            self._batch_ok_count = 0
            self._batch_fail_count = 0
            self._batch_skip_count = 0
            self._batch_total_target = 0
            self._batch_cancelled_by_user = False
        if stage_label:
            self._batch_last_stage_label = stage_label

        active_and_queued = max(len(work_items), self._count_active_or_queued_tasks())
        done_cnt = self._batch_completed_count
        if work_items or done_cnt > 0:
            self._batch_total_target = max(self._batch_total_target, done_cnt + active_and_queued)
        total_cnt = self._batch_total_target

        if total_cnt > 1:
            if self.progress_bar.maximum() != total_cnt:
                self.progress_bar.setRange(0, total_cnt)
            self.progress_bar.setFormat(f"{done_cnt}/{total_cnt} (%p%)")
            self.progress_bar.setValue(min(done_cnt, total_cnt))
        elif total_cnt == 1 and done_cnt > 0:
            if self.progress_bar.maximum() != 1:
                self.progress_bar.setRange(0, 1)
            self.progress_bar.setFormat(f"{done_cnt}/1 (%p%)")
            self.progress_bar.setValue(1)
        else:
            if self.progress_bar.maximum() != 0:
                self.progress_bar.setRange(0, 0)

        (k0, tid0), (stage0, t_start0) = items[0]
        if k0 == "import":
            dno0 = "导入解析"
        elif k0 == "archive":
            dno0 = "归档与MD5比对"
        else:
            dno0 = self.task_map[tid0].drawing_number if tid0 in self.task_map else tid0
        el0 = max(0, int(now - t_start0))
        longest_el = max(max(0, int(now - t_s)) for _k, (_st, t_s) in items)
        elapsed_batch = max(0.0, now - self._batch_run_started_at)
        since_last = max(0, int(now - self._batch_last_progress_at))

        extra = f" 等 {len(items)} 项并发中" if len(items) > 1 else ""
        msg_parts = [f"{stage_label} · {dno0}{extra} · {stage0} ({el0}s)"]
        if total_cnt > 1:
            msg_parts.append(f"{done_cnt}/{total_cnt}")
        if done_cnt >= 2 and elapsed_batch >= 10.0:
            rate_per_min = done_cnt / (elapsed_batch / 60.0)
            msg_parts.append(f"{rate_per_min:.1f}张/分")
            remaining = max(0, total_cnt - done_cnt)
            if remaining > 0 and rate_per_min > 0.0:
                eta_min = remaining / rate_per_min
                msg_parts.append(f"约剩{eta_min:.1f}分")
        if done_cnt >= 1:
            msg_parts.append(f"上次完成 {since_last}s前")

        is_slow = bool(since_last >= 90 and longest_el >= 90)
        if is_slow:
            msg_parts.append(f"当前件耗时较长({longest_el}s)")
        self.lbl_activity.setText(" · ".join(msg_parts))
        self._set_activity_running_style(True)
        self._set_activity_slow_style(is_slow)

        # Update table status cell text live with compact elapsed seconds
        for (kind, tid), (stage, t_start) in items:
            if kind in ("import", "archive"):
                continue
            el = max(0, int(now - t_start))
            col = 3 if kind == "ai" else (4 if kind == "sw" else 5)
            tag = "脚本" if "脚本" in stage else ("扶正" if "扶正" in stage else ("建模" if kind == "sw" else ("质检" if kind == "qa" else "识图")))
            live_txt = f"{tag} {el}s"
            r = self._find_task_row(tid)
            if r >= 0:
                cell = self.tbl.item(r, col)
                if cell:
                    cell.setText(live_txt)

    def _state_file(self) -> Path:
        out_dir = Path(self.cfg.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / "bp2sw_project_state.json"

    def _repolish_widget(self, widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _on_banner_primary_clicked(self) -> None:
        if self._active_package is not None:
            self._open_active_package_folder()
        else:
            self._ui_pack_current_to_package()

    def _on_banner_switch_clicked(self) -> None:
        if self._active_package is not None:
            self._ui_switch_to_folder_mode()
        else:
            self.open_workspace_wizard()

    def _set_project_panel_visible(self, visible: bool, save: bool = True) -> None:
        show = bool(visible)
        if hasattr(self, "project_panel"):
            self.project_panel.setVisible(show)
        if hasattr(self, "act_toggle_project_panel"):
            self.act_toggle_project_panel.blockSignals(True)
            self.act_toggle_project_panel.setChecked(show)
            self.act_toggle_project_panel.blockSignals(False)
        if hasattr(self, "btn_toggle_project_panel"):
            self.btn_toggle_project_panel.blockSignals(True)
            self.btn_toggle_project_panel.setChecked(show)
            self.btn_toggle_project_panel.blockSignals(False)
        if save:
            self.cfg.show_project_panel = show
            self._save_cfg()

    def _refresh_duplicate_report(self) -> DuplicateReport:
        self._duplicate_report = find_duplicate_tasks(self.tasks)
        return self._duplicate_report

    def _refresh_project_panel(
        self,
        *,
        apply_if_changed: bool = True,
        refresh_fs: bool = True,
        async_fs: bool = False,
    ) -> None:
        dup_report = self._refresh_duplicate_report()
        if not hasattr(self, "project_panel"):
            return
        effective_kind, effective_val = self.project_panel.refresh_state(
            active_package=self._active_package,
            tasks=self.tasks,
            recent_packages=self.cfg.recent_packages,
            output_dir=self.cfg.output_dir,
            active_filter=(self._panel_filter_kind, self._panel_filter_value),
            has_valid_spec=self._has_valid_spec,
            duplicate_task_ids=dup_report.all_involved_task_ids,
            refresh_fs=refresh_fs,
            async_fs=async_fs,
        )
        if (effective_kind, effective_val) != (self._panel_filter_kind, self._panel_filter_value):
            self._panel_filter_kind = effective_kind
            self._panel_filter_value = effective_val
            if apply_if_changed:
                self._apply_table_filter()

    def _schedule_deferred_ui_refresh(self, *, refresh_fs: bool = False) -> None:
        if refresh_fs:
            self._deferred_ui_refresh_fs = True
        if self._closing or not hasattr(self, "_deferred_ui_refresh_timer"):
            return
        if not self._deferred_ui_refresh_timer.isActive():
            self._deferred_ui_refresh_timer.start()

    def _flush_deferred_ui_refresh(self) -> None:
        if hasattr(self, "_deferred_ui_refresh_timer") and self._deferred_ui_refresh_timer.isActive():
            self._deferred_ui_refresh_timer.stop()
        need_fs = self._deferred_ui_refresh_fs
        self._deferred_ui_refresh_fs = False
        if self._closing or not shiboken6.isValid(self):
            return
        self._refresh_project_panel(
            apply_if_changed=True,
            refresh_fs=need_fs,
            async_fs=need_fs,
        )

    def _on_project_panel_filter_changed(self, filter_kind: str, filter_value: str) -> None:
        self._panel_filter_kind = filter_kind or "all"
        self._panel_filter_value = filter_value or ""
        if self._panel_filter_kind == "status" and self._panel_filter_value == "duplicate":
            self._refresh_duplicate_report()
        self._apply_table_filter()

    def _task_matches_panel_filter(self, task: TaskRecord) -> bool:
        return task_matches_panel_filter(
            task,
            self._panel_filter_kind,
            self._panel_filter_value,
            has_valid_spec=self._has_valid_spec,
            duplicate_task_ids=self._duplicate_report.all_involved_task_ids,
        )

    def _is_task_archived_in_package(self, task: TaskRecord) -> bool:
        pkg = self._active_package
        if pkg is None:
            return False
        src = (task.source_path or "").strip()
        if not src:
            return False
        return bool(pkg.to_rel_path(src))

    def _refresh_project_mode_ui(self, *, refresh_panel: bool = True) -> None:
        is_pkg = self._active_package is not None
        for act in (
            self.act_pkg_open_dir,
            self.act_pkg_export_zip,
            self.act_pkg_merge,
            self.act_pkg_backup_now,
            self.act_pkg_restore,
            self.act_pkg_open_backups,
            self.act_pkg_switch_folder,
            self.act_file_export_zip,
            self.act_file_merge_pkg,
            self.act_file_backup_now,
            self.act_file_restore_backup,
            self.act_file_open_backups,
        ):
            act.setEnabled(is_pkg)

        p = self._theme_palette
        mode_val = "package" if is_pkg else "folder"
        if is_pkg and self._active_package is not None:
            pkg = self._active_package
            self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} — [项目包] {pkg.root.name}")
            self.btn_import_menu.setText("归档导入")
            self.btn_import_menu.setToolTip(
                f"点击导入图纸到项目包 {pkg.root.name}（自动复制归档至 00_原始图纸_Sources\\）"
            )
            self.btn_project_mode.setText(f"项目包模式: {pkg.root.name}")
            self.btn_project_mode.setToolTip(
                f"当前设备项目包：{pkg.root}\n"
                "所有图纸、解析规格 JSON、BOM 与 SolidWorks 输出均保存在此项目包内。\n"
                "点击打开项目包管理菜单"
            )
            self.btn_project_mode.setIcon(
                make_icon("database", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )
            self.lbl_banner_pill.setText("项目包模式")
            self.lbl_banner_title.setText(pkg.root.name)
            self.lbl_banner_title.setToolTip(str(pkg.root))
            self.lbl_banner_desc.setText(
                "新导入图纸自动复制归档到包内 00_原始图纸_Sources\\ · 所有输出保存在包内"
            )
            self.btn_banner_primary.setText("打开包目录")
            self.btn_banner_primary.setIcon(
                make_icon("folder-open", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )
            self.btn_banner_switch.setText("切回临时模式")
            self.btn_banner_switch.setIcon(
                make_icon("folder", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )
        else:
            out_name = Path(self.cfg.output_dir).name or self.cfg.output_dir
            self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} — [临时/目录模式]")
            self.btn_import_menu.setText("临时导入")
            self.btn_import_menu.setToolTip(
                "点击临时导入图纸（原图保留原地不复制，仅写 .bp2sw_folder.json 缓存）"
            )
            self.btn_project_mode.setText("文件夹模式: .bp2sw_folder.json")
            self.btn_project_mode.setToolTip(
                "当前为文件夹模式，识图结果自动保存在各自目录的 .bp2sw_folder.json 中。\n"
                "点击打开项目包管理菜单"
            )
            self.btn_project_mode.setIcon(
                make_icon("folder", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )
            self.lbl_banner_pill.setText("临时/目录模式")
            self.lbl_banner_title.setText("当前未打开项目包")
            self.lbl_banner_title.setToolTip(self.cfg.output_dir)
            self.lbl_banner_desc.setText(
                f"原图保留在原目录不复制（写 .bp2sw_folder.json）· 输出目录：{out_name}"
            )
            self.btn_banner_primary.setText("打包为项目包")
            self.btn_banner_primary.setIcon(
                make_icon("package", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )
            self.btn_banner_switch.setText("工作区向导")
            self.btn_banner_switch.setIcon(
                make_icon("compass", p.text_secondary, disabled_color=p.text_disabled, size=14)
            )

        self.workspace_banner.setProperty("mode", mode_val)
        self._repolish_widget(self.workspace_banner)
        self.lbl_banner_pill.setProperty("mode", mode_val)
        self._repolish_widget(self.lbl_banner_pill)
        self._repolish_widget(self.lbl_banner_title)
        self._repolish_widget(self.lbl_banner_desc)
        if refresh_panel:
            self._refresh_project_panel(refresh_fs=True)
        self._refresh_quote_sync_bar()
        self._emit_tab_meta()

    # ------------------------------------------------------------------
    # Multi-Project Shell Helpers & Complete File Menu Handlers
    # ------------------------------------------------------------------
    def get_tab_meta(self) -> Tuple[str, str, str, str]:
        """Return (project_id, title, badge_text, tooltip_path) for shell tab strip."""
        if self._active_package is not None:
            title = self._active_package.root.name
            tooltip = str(self._active_package.root)
        else:
            out_name = Path(self.cfg.output_dir).name or "临时工作区"
            title = f"临时: {out_name}"
            tooltip = str(self.cfg.output_dir)

        ai_cnt = sum(1 for k, _t in self._running_jobs if k == "ai")
        sw_cnt = sum(1 for k, _t in self._running_jobs if k == "sw")
        qa_cnt = sum(1 for k, _t in self._running_jobs if k == "qa")
        if ai_cnt > 0:
            badge = f"识图 {ai_cnt}"
        elif sw_cnt > 0:
            badge = f"建模 {sw_cnt}"
        elif qa_cnt > 0:
            badge = f"质检 {qa_cnt}"
        else:
            badge = f"{len(self.tasks)} 项" if self.tasks else ""
        return (self.project_id, title, badge, tooltip)

    def _emit_tab_meta(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.project_tab_meta_changed.emit(*self.get_tab_meta())

    def has_running_jobs(self) -> bool:
        return self._has_active_or_queued_jobs()

    def _populate_recent_packages_menu(self) -> None:
        if not hasattr(self, "menu_recent_packages"):
            return
        self.menu_recent_packages.clear()
        recents = list(self.cfg.recent_packages or [])
        if not recents:
            empty_act = QAction("(暂无最近项目)", self)
            empty_act.setEnabled(False)
            self.menu_recent_packages.addAction(empty_act)
            return
        for raw_p in recents:
            p = Path(raw_p)
            label = f"{p.name}  ({p.parent})"
            act = QAction(label, self)
            act.setToolTip(str(p))
            act.triggered.connect(lambda _c=False, _path=str(p): self._open_recent_from_file_menu(_path))
            self.menu_recent_packages.addAction(act)

    def _open_recent_from_file_menu(self, pkg_path: str) -> None:
        if self.embedded_in_shell:
            self.open_project_in_new_tab_requested.emit(pkg_path)
            return
        self._ui_open_recent_package(pkg_path)

    def _ui_open_project_package_in_new_tab(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "选择要在新标签页打开的设备项目包 (.bp2sw)",
            self.cfg.last_import_dir,
        )
        if not folder:
            return
        if self.embedded_in_shell:
            self.open_project_in_new_tab_requested.emit(folder)
            return
        try:
            self.open_project_package(folder)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "打开项目包失败", str(exc))

    def _ui_new_temp_workspace_tab(self) -> None:
        if self.embedded_in_shell:
            self.new_project_tab_requested.emit("")
            return
        self._ui_switch_to_folder_mode()

    def _ui_close_current_tab(self) -> None:
        if self.embedded_in_shell:
            self.close_current_tab_requested.emit()
            return
        self.close()

    def _ui_save_project_now(self) -> None:
        self._save_state()
        self.log("已立即保存当前项目状态。")

    def _open_current_project_or_output_folder(self) -> None:
        if self._active_package is not None:
            self._open_active_package_folder()
            return
        self._open_output_folder()

    def _ui_exit_application(self) -> None:
        if self.embedded_in_shell:
            self.exit_application_requested.emit()
            return
        self.close()

    def _ui_import_package_zip(self) -> None:
        zip_path, _ = QFileDialog.getOpenFileName(
            self,
            "选择要导入的项目包压缩档 (.zip)",
            self.cfg.last_import_dir,
            "ZIP Archive (*.zip)",
        )
        if not zip_path:
            return
        dest_parent = QFileDialog.getExistingDirectory(
            self,
            "选择项目包解压存放目录",
            self.cfg.last_import_dir,
        )
        if not dest_parent:
            return
        parent_p = Path(dest_parent).resolve()
        try:
            pkg_dir = EquipmentProjectPackage.import_zip(zip_path, parent_p)
        except (zipfile.BadZipFile, ProjectStoreError, OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入项目包失败", str(exc))
            return

        self.cfg.last_import_dir = str(parent_p)
        self.cfg.record_recent_package(pkg_dir)
        self._save_cfg()
        if self.embedded_in_shell:
            self.open_project_in_new_tab_requested.emit(str(pkg_dir))
            return
        try:
            self.open_project_package(pkg_dir)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "打开导入的项目包失败", str(exc))

    # ------------------------------------------------------------------
    # Dual-Workspace Quote Tab Integration (Lazy Embedded mfg_quote)
    # ------------------------------------------------------------------
    def _eligible_quote_task_count(self) -> int:
        ready, _skipped = partition_quote_ready_tasks(self.tasks, bom_data=self.bom_data)
        return len(ready)

    def _compute_quote_sync_signature(self) -> Tuple[object, ...]:
        pkg_root = str(self._active_package.root) if self._active_package is not None else ""
        task_sigs = tuple(
            (
                t.task_id,
                t.drawing_number,
                t.part_name,
                t.material,
                t.bom_qty,
                t.bom_weight_kg,
                t.calculated_mass_kg,
                t.spec_json,
                t.part_path,
                t.image_path,
                t.effective_group(),
                tuple(t.tags),
                bool(t.manual_non_part),
            )
            for t in self.tasks
        )
        bom_sig = tuple(
            sorted(
                (
                    str(k),
                    str(v.get("part_name") or ""),
                    str(v.get("material") or ""),
                    str(v.get("qty") or ""),
                    v.get("weight_kg"),
                )
                for k, v in self.bom_data.items()
                if isinstance(v, dict)
            )
        )
        return (pkg_root, str(self.cfg.output_dir), bom_sig, task_sigs)

    def _refresh_quote_sync_bar(self) -> None:
        if not hasattr(self, "btn_sync_to_quote"):
            return
        ready, skipped_cnt = partition_quote_ready_tasks(self.tasks, bom_data=self.bom_data)
        eligible = len(ready)
        self.btn_sync_to_quote.setText(f"同步已识图零件生成工艺 ({eligible})")

        pkg_root = self._active_package.root if self._active_package is not None else None
        export_dir = resolve_quote_workspace_dir(
            active_package_root=pkg_root,
            output_dir=self.cfg.output_dir,
        )
        if pkg_root is not None:
            linked = f"已关联项目包：{pkg_root.name}"
        else:
            out_name = Path(self.cfg.output_dir).name or self.cfg.output_dir
            linked = f"已关联输出目录：{out_name}"

        skip_note = f"（已跳过未识图 {skipped_cnt} 项）" if skipped_cnt > 0 else ""
        wb = self.quote_workbench
        if self.embedded_in_shell:
            if wb is not None and wb._external_mode and wb.result is not None:
                synced_n = wb.result.total_part_types
                text = (
                    f"已同步 {synced_n} 项 / 可同步 {eligible} 项已识图零件"
                    f"（归档：{export_dir.name}）{skip_note}"
                )
            else:
                text = (
                    f"已同步 0 项 / 可同步 {eligible} 项已识图零件"
                    f"（归档：{export_dir.name}）{skip_note}"
                )
        elif wb is not None and wb._external_mode and wb.result is not None:
            synced_n = wb.result.total_part_types
            text = f"{linked} | 报价归档：{export_dir.name} | 已同步 {synced_n} 项 / 可同步 {eligible} 项{skip_note}"
        else:
            text = f"{linked} | 报价归档：{export_dir.name} | 可同步已识图 {eligible} 项{skip_note}"
        self.lbl_quote_sync_status.setText(text)
        self.lbl_quote_sync_status.setToolTip(str(export_dir))

    def _on_child_rates_changed(self, rates: object) -> None:
        if self._applying_shared_rates or not self.embedded_in_shell:
            return
        shell = self.window()
        if shell is not None and shell is not self and hasattr(shell, "sync_shared_rates_config"):
            shell.sync_shared_rates_config(rates, exclude_project_id=self.project_id)

    def apply_shared_rates(self, rates: object) -> None:
        """Update embedded quote workbench rates from another shell tab without looping."""
        if self.quote_workbench is None or self._applying_shared_rates:
            return
        self._applying_shared_rates = True
        try:
            self.quote_workbench.apply_shared_rates(rates)
        finally:
            self._applying_shared_rates = False

    def ensure_quote_workbench(
        self,
        *,
        config_dir: Optional[Path] = None,
        initial_section: Optional[str] = None,
    ) -> MfgQuoteMainWindow:
        """Lazily instantiate the embedded mfg_quote workbench on first Tab 1 access or sync."""
        if self.quote_workbench is None:
            from mfg_quote.gui.main_window import MainWindow as MfgQuoteMainWindow

            wb = MfgQuoteMainWindow(
                config_dir=config_dir,
                auto_load_default=False,
                embedded=True,
                initial_theme_id=self._theme_palette.id,
            )
            wb.set_process_only_mode(True)
            if self.embedded_in_shell:
                wb.set_shell_chrome_compact(True)
            if initial_section in ("process", "cost", "master") and (
                not self.embedded_in_shell or wb._shell_section != initial_section
            ):
                wb.set_shell_section(initial_section)
            self.quote_workbench_layout.addWidget(wb)
            wb.recalc_sync_requested.connect(self._on_quote_recalc_sync_requested)
            if self.embedded_in_shell:
                wb.rate_settings.rates_changed.connect(self._on_child_rates_changed)
                wb.shell_section_requested.connect(self.set_shell_section)
                wb.shell_status_text_changed.connect(self._set_unified_quote_status_text)
                if wb.result is not None:
                    init_status = (
                        f"复审: {wb.result.reviewed_part_count}/{wb.result.total_part_types}"
                        f" | 工艺库: {wb.db.db_path.name}"
                    )
                else:
                    init_status = f"复审: 0/0 | 工艺库: {wb.db.db_path.name}"
                self._set_unified_quote_status_text(init_status)
            self.quote_workbench = wb
            self._refresh_quote_sync_bar()
        return self.quote_workbench

    def _set_unified_quote_status_text(self, text: str) -> None:
        """Elide unified quote status text to keep 1280x760 status bar compact with full tooltip."""
        if not hasattr(self, "lbl_quote_status_unified"):
            return
        full_text = str(text or "")
        elided = QFontMetrics(self.lbl_quote_status_unified.font()).elidedText(
            full_text,
            Qt.TextElideMode.ElideRight,
            300,
        )
        self.lbl_quote_status_unified.setText(elided)
        self.lbl_quote_status_unified.setToolTip(full_text)

    def set_shell_section(self, section: str) -> None:
        """Switch active section when embedded in MultiProjectShellWindow's activity rail."""
        if section not in ("blueprint", "process", "cost", "master"):
            return
        if self._syncing_shell_section:
            return
        self._syncing_shell_section = True
        try:
            if section == "blueprint":
                self._shell_section = "blueprint"
                if self.embedded_in_shell:
                    if hasattr(self, "lbl_token_stats"):
                        self.lbl_token_stats.setVisible(True)
                    if hasattr(self, "lbl_stats"):
                        self.lbl_stats.setVisible(True)
                if hasattr(self, "lbl_quote_status_unified"):
                    self.lbl_quote_status_unified.setVisible(False)
                if self.workspace_tabs.currentIndex() != 0:
                    self.workspace_tabs.setCurrentIndex(0)
            else:
                self._shell_section = section
                if section in ("process", "cost"):
                    self._last_quote_section = section
                was_created = self.quote_workbench is None
                wb = self.ensure_quote_workbench(initial_section=section)
                if not was_created or wb._shell_section != section:
                    wb.set_shell_section(section)
                if hasattr(self, "quote_sync_bar"):
                    self.quote_sync_bar.setVisible(section == "process")
                if self.embedded_in_shell:
                    if hasattr(self, "lbl_token_stats"):
                        self.lbl_token_stats.setVisible(False)
                    if hasattr(self, "lbl_stats"):
                        self.lbl_stats.setVisible(False)
                if hasattr(self, "lbl_quote_status_unified"):
                    self.lbl_quote_status_unified.setVisible(True)
                if self.workspace_tabs.currentIndex() != 1:
                    self.workspace_tabs.setCurrentIndex(1)
            self.shell_section_changed.emit(self._shell_section)
        finally:
            self._syncing_shell_section = False

    def _on_quote_recalc_sync_requested(self) -> None:
        wb = self.quote_workbench
        if wb is None:
            return
        if (not wb._external_mode) and (wb.result is not None):
            return
        ready_tasks, _skipped = partition_quote_ready_tasks(self.tasks, bom_data=self.bom_data)
        cur_sig = self._compute_quote_sync_signature()
        if len(ready_tasks) > 0 and (not wb._raw_parts or cur_sig != self._last_quote_sync_sig):
            self.sync_tasks_to_quote_workspace()
            wb._recalc_synced_this_click = True

    def sync_tasks_to_quote_workspace(self) -> Optional[ProjectAnalysisResult]:
        """Convert analyzed bp2sw part tasks and push them live into the embedded mfg_quote workbench."""
        wb = self.ensure_quote_workbench()
        ready_tasks, skipped_cnt = partition_quote_ready_tasks(self.tasks, bom_data=self.bom_data)
        parts = task_records_to_part_items(ready_tasks, bom_data=self.bom_data)
        pkg_root = self._active_package.root if self._active_package is not None else None
        export_dir = resolve_quote_workspace_dir(
            active_package_root=pkg_root,
            output_dir=self.cfg.output_dir,
        )
        if pkg_root is not None:
            proj_name = pkg_root.stem or pkg_root.name
        else:
            proj_name = Path(self.cfg.output_dir).name or "蓝图转SW项目"

        res = wb.load_external_parts(
            parts,
            project_name=proj_name,
            export_dir=export_dir,
            source_label="蓝图转 SW 工作台",
            bom_path=self._last_bom_path or None,
            skipped_unanalyzed_count=skipped_cnt,
        )
        self._last_quote_sync_sig = self._compute_quote_sync_signature()
        self._refresh_quote_sync_bar()
        self.log(
            f"[工艺报价同步] 已向制造工艺与成本报价工作台同步 {len(parts)} 项已识图零件"
            f"（跳过未识图 {skipped_cnt} 项，目录：{export_dir}）"
        )
        return res

    def _on_workspace_tab_changed(self, index: int) -> None:
        if index != 1:
            if self.embedded_in_shell and not self._syncing_shell_section:
                self._shell_section = "blueprint"
                if hasattr(self, "lbl_token_stats"):
                    self.lbl_token_stats.setVisible(True)
                if hasattr(self, "lbl_stats"):
                    self.lbl_stats.setVisible(True)
                if hasattr(self, "lbl_quote_status_unified"):
                    self.lbl_quote_status_unified.setVisible(False)
                self.shell_section_changed.emit("blueprint")
            return
        wb = self.ensure_quote_workbench()
        wb.apply_embedded_theme(self._theme_palette.id)
        if self.embedded_in_shell and not self._syncing_shell_section:
            if self._shell_section == "blueprint":
                self._shell_section = self._last_quote_section
            wb.set_shell_section(self._shell_section)
            if hasattr(self, "quote_sync_bar"):
                self.quote_sync_bar.setVisible(self._shell_section == "process")
            if hasattr(self, "lbl_token_stats"):
                self.lbl_token_stats.setVisible(False)
            if hasattr(self, "lbl_stats"):
                self.lbl_stats.setVisible(False)
            if hasattr(self, "lbl_quote_status_unified"):
                self.lbl_quote_status_unified.setVisible(True)
            self.shell_section_changed.emit(self._shell_section)
        self._refresh_quote_sync_bar()

        ready_tasks, skipped_cnt = partition_quote_ready_tasks(self.tasks, bom_data=self.bom_data)
        cur_sig = self._compute_quote_sync_signature()
        has_separate_standalone = (not wb._external_mode) and (wb.result is not None)
        if has_separate_standalone:
            return

        if len(ready_tasks) == 0:
            pkg_root = self._active_package.root if self._active_package is not None else None
            export_dir = resolve_quote_workspace_dir(
                active_package_root=pkg_root,
                output_dir=self.cfg.output_dir,
            )
            proj_name = (pkg_root.stem or pkg_root.name) if pkg_root is not None else (Path(self.cfg.output_dir).name or "蓝图转SW项目")
            wb.load_external_parts(
                [],
                project_name=proj_name,
                export_dir=export_dir,
                source_label="蓝图转 SW 工作台",
                bom_path=self._last_bom_path or None,
                skipped_unanalyzed_count=skipped_cnt,
            )
            self._last_quote_sync_sig = cur_sig
            self._refresh_quote_sync_bar()
            return

        if self.chk_auto_sync_quote.isChecked() and cur_sig != self._last_quote_sync_sig:
            self.sync_tasks_to_quote_workspace()

    def _popup_project_menu_from_status(self) -> None:
        pos = self.btn_project_mode.mapToGlobal(self.btn_project_mode.rect().topLeft())
        self.project_menu.exec(pos)

    def _enter_package_output_scope(self, pkg_root: Path, *, snapshot_standalone: bool = True) -> None:
        if snapshot_standalone and (not self.cfg.active_package_path or not self.cfg.standalone_output_dir):
            self.cfg.standalone_output_dir = self.cfg.output_dir
            self.cfg.standalone_use_type_subfolders = self.cfg.use_type_subfolders
            self.cfg.standalone_parts_output_dir = self.cfg.parts_output_dir
            self.cfg.standalone_drawings_output_dir = self.cfg.drawings_output_dir
        self.cfg.active_package_path = str(pkg_root)
        self.cfg.record_recent_package(pkg_root)
        self.cfg.output_dir = str(pkg_root)
        self.cfg.use_type_subfolders = True
        self.cfg.parts_output_dir = ""
        self.cfg.drawings_output_dir = ""
        self._save_cfg()
        self.sw_worker.update_config(dataclasses.replace(self.cfg))
        self._refresh_engine_label()

    def _restore_standalone_output_scope(self) -> None:
        self.cfg.active_package_path = ""
        if self.cfg.standalone_output_dir:
            self.cfg.output_dir = self.cfg.standalone_output_dir
            self.cfg.use_type_subfolders = self.cfg.standalone_use_type_subfolders
            self.cfg.parts_output_dir = self.cfg.standalone_parts_output_dir
            self.cfg.drawings_output_dir = self.cfg.standalone_drawings_output_dir
        self._save_cfg()
        self.sw_worker.update_config(dataclasses.replace(self.cfg))
        self._refresh_engine_label()

    def _find_task_row(self, tid: str) -> int:
        idx = self._task_row_index.get(tid)
        if idx is not None and 0 <= idx < len(self.tasks) and self.tasks[idx].task_id == tid:
            return idx
        for r, t in enumerate(self.tasks):
            if t.task_id == tid:
                self._task_row_index[tid] = r
                return r
        return -1

    def _on_async_log_requested(self, msg: str) -> None:
        if not self._closing and shiboken6.isValid(self):
            self.log(msg)

    def _on_async_save_reschedule(self) -> None:
        if (
            not self._closing
            and shiboken6.isValid(self)
            and self._state_dirty
            and hasattr(self, "_save_state_timer")
            and not self._save_state_timer.isActive()
        ):
            self._save_state_timer.start()

    def _schedule_save_state(self) -> None:
        self._state_dirty = True
        if self._closing or not hasattr(self, "_save_state_timer"):
            return
        if not self._save_state_timer.isActive():
            self._save_state_timer.start()

    def _wait_for_async_save_state(self, timeout_s: float = 5.0) -> None:
        if hasattr(self, "_save_state_timer") and self._save_state_timer.isActive():
            self._save_state_timer.stop()
        with self._save_state_lock:
            save_th = self._save_state_thread
        if save_th is not None and save_th.is_alive():
            save_th.join(timeout=timeout_s)

    def _flush_save_state_async(self) -> None:
        if self._closing or not self._state_dirty:
            return
        with self._save_state_lock:
            if self._save_state_thread is not None and self._save_state_thread.is_alive():
                if hasattr(self, "_save_state_timer") and not self._save_state_timer.isActive():
                    self._save_state_timer.start()
                return
            snap_tasks = [t.model_copy(deep=True) for t in self.tasks]
            pkg_ref = self._active_package
            state_file = self._state_file()
            out_dir = self.cfg.output_dir
            bom_path = self._last_bom_path
            layout_mode = self.cfg.output_layout_mode
            snap_sidecar_vers = dict(self._sidecar_write_versions)
            snap_allow_empty = bool(self._user_cleared_all_tasks)
            self._save_state_seq += 1
            seq = self._save_state_seq
            self._state_dirty = False
            th = threading.Thread(
                target=self._run_save_state_worker,
                args=(
                    seq,
                    snap_tasks,
                    pkg_ref,
                    state_file,
                    out_dir,
                    bom_path,
                    layout_mode,
                    snap_sidecar_vers,
                    snap_allow_empty,
                ),
                name="SaveStateWorker",
                daemon=True,
            )
            self._save_state_thread = th
            th.start()

    def _format_sidecar_skip_warnings(self, sidecar_warnings: Sequence[Tuple[str, str]]) -> List[str]:
        msgs: List[str] = []
        for src_str, err_msg in sidecar_warnings:
            parent_dir = str(Path(src_str).parent)
            norm_p = os.path.normcase(os.path.abspath(parent_dir))
            if norm_p not in self._warned_readonly_folders:
                self._warned_readonly_folders.add(norm_p)
                msgs.append(
                    f"[伴生元数据跳过] 无法写入 {parent_dir} 下的 *.bp2sw.json：{err_msg}"
                )
        return msgs

    def _run_save_state_worker(
        self,
        seq: int,
        snap_tasks: List[TaskRecord],
        pkg_ref: Optional[EquipmentProjectPackage],
        state_file: Path,
        out_dir: str,
        bom_path: str,
        layout_mode: str = "centralized",
        snap_sidecar_vers: Optional[Dict[str, int]] = None,
        allow_empty_overwrite: bool = False,
    ) -> None:
        log_msgs: List[str] = []
        try:
            with self._save_state_commit_lock:
                if pkg_ref is not None:
                    pkg_ref.save_tasks(snap_tasks)
                    if allow_empty_overwrite and len(snap_tasks) == 0:
                        with self._save_state_lock:
                            self._user_cleared_all_tasks = False
                else:
                    wrote_ok, protect_msg = _write_folder_state_safely(
                        state_file,
                        snap_tasks,
                        allow_empty_overwrite=allow_empty_overwrite,
                    )
                    if not wrote_ok:
                        logger.warning("%s (%s)", protect_msg, state_file)
                        log_msgs.append(protect_msg)
                    else:
                        if allow_empty_overwrite and len(snap_tasks) == 0:
                            with self._save_state_lock:
                                self._user_cleared_all_tasks = False
                        warnings = sync_folder_manifests_for_tasks(
                            snap_tasks,
                            output_dir=out_dir,
                            bom_path=bom_path,
                        )
                        for folder_str, err_msg in warnings:
                            norm_f = os.path.normcase(os.path.abspath(folder_str))
                            if norm_f not in self._warned_readonly_folders:
                                self._warned_readonly_folders.add(norm_f)
                                log_msgs.append(
                                    f"[目录清单跳过] 无法写入 {folder_str} 的 .bp2sw_folder.json（可能为只读目录）：{err_msg}"
                                )
                        if layout_mode == "sidecar":
                            base_vers = snap_sidecar_vers if snap_sidecar_vers is not None else {}
                            with self._save_state_lock:
                                fresh_tasks = [
                                    t
                                    for t in snap_tasks
                                    if self._sidecar_write_versions.get(t.task_id, 0)
                                    == base_vers.get(t.task_id, 0)
                                ]
                            sc_warnings = sync_sidecars_for_tasks(fresh_tasks)
                            log_msgs.extend(self._format_sidecar_skip_warnings(sc_warnings))
                with self._save_state_lock:
                    self._save_state_committed_seq = max(self._save_state_committed_seq, seq)
        except Exception as exc:
            if not self._closing:
                log_msgs.append(f"[状态保存失败] {exc}")
        finally:
            with self._save_state_lock:
                if self._save_state_thread is threading.current_thread():
                    self._save_state_thread = None
                need_resched = bool(self._state_dirty)
            if not self._closing and shiboken6.isValid(self):
                for m in log_msgs:
                    try:
                        self._async_log_requested.emit(m)
                    except RuntimeError:
                        break
                if need_resched:
                    try:
                        self._async_save_reschedule.emit()
                    except RuntimeError:
                        pass

    def _shutdown_archive_worker(self, timeout_ms: int = 3000) -> None:
        if self._archive_worker is None:
            return
        worker = self._archive_worker
        self._archive_worker = None
        for sig_name in ("progress", "archive_finished", "archive_failed"):
            sig = getattr(worker, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
        if not worker.shutdown(timeout_ms):
            _retire_qthread(worker)
        else:
            worker.deleteLater()
        self._clear_job_running("archive", "__archive__")

    def _schedule_excel_export(self) -> None:
        if not self.cfg.export_progress_xlsx or self._closing or not hasattr(self, "_excel_export_timer"):
            return
        xlsx = str(Path(self.cfg.output_dir) / "建模与出图进度表.xlsx")
        snap_tasks = [t.model_copy(deep=True) for t in self.tasks]
        with self._excel_export_lock:
            self._excel_export_seq += 1
            seq = self._excel_export_seq
            self._excel_dirty = True
            self._excel_pending_snapshot = (seq, snap_tasks, xlsx)
        if not self._excel_export_timer.isActive():
            self._excel_export_timer.start()

    def _flush_excel_export_async(self) -> None:
        if self._closing or not self.cfg.export_progress_xlsx:
            return
        with self._excel_export_lock:
            pending = self._excel_pending_snapshot
            if pending is None:
                return
            if self._excel_export_thread is not None and self._excel_export_thread.is_alive():
                if not self._excel_export_timer.isActive():
                    self._excel_export_timer.start()
                return
            self._excel_pending_snapshot = None
            th = threading.Thread(
                target=self._run_excel_export_worker,
                args=(pending,),
                name="ExcelExport",
                daemon=True,
            )
            self._excel_export_thread = th
            th.start()

    def _run_excel_export_worker(self, pending: Tuple[int, List[TaskRecord], str]) -> None:
        seq, snap_tasks, xlsx_path = pending
        err_msg: Optional[str] = None
        try:
            with self._excel_commit_lock:
                export_progress_excel(snap_tasks, xlsx_path)
                with self._excel_export_lock:
                    self._excel_committed_seq = max(self._excel_committed_seq, seq)
                    if seq >= self._excel_export_seq and self._excel_pending_snapshot is None:
                        self._excel_dirty = False
        except PermissionError as exc:
            err_msg = f"进度表 Excel 可能正被 WPS/Excel 打开占用，已跳过本次自动刷新: {exc}"
        except Exception as exc:
            err_msg = f"自动导出进度表 Excel 失败: {exc}"
        if err_msg:
            logger.warning("%s", err_msg)
            if not self._closing and shiboken6.isValid(self):
                QTimer.singleShot(0, lambda m=err_msg: self.log(f"[进度表警告] {m}") if (not self._closing and shiboken6.isValid(self)) else None)
        with self._excel_export_lock:
            self._excel_export_thread = None
            has_more = self._excel_pending_snapshot is not None
        if has_more and not self._closing and shiboken6.isValid(self):
            QTimer.singleShot(0, lambda: self._excel_export_timer.start() if (not self._closing and shiboken6.isValid(self) and not self._excel_export_timer.isActive()) else None)

    def _refresh_active_preview_now(self) -> None:
        if hasattr(self, "_preview_debounce_timer") and self._preview_debounce_timer.isActive():
            self._preview_debounce_timer.stop()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._load_tab_images(self.center_tabs.currentIndex(), force=True)

    def _refresh_workspace_live_view(
        self,
        *,
        is_busy: bool,
        has_unsaved_edit: bool,
        log_msg: Optional[str] = None,
    ) -> int:
        exclude_ids: Set[str] = {
            tid for kind, tid in self._running_jobs if kind not in ("import", "archive")
        }
        if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
            exclude_ids.update(self.sw_worker.active_build_task_ids())
        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)):
            try:
                for row in self.sw_worker.list_queue_snapshot():
                    tid = str(row.get("task_id") or "")
                    if tid:
                        exclude_ids.add(tid)
            except Exception as exc:
                logger.debug("Failed reading SW queue snapshot during refresh: %s", exc)
        try:
            for entry in self._run_queue.snapshot():
                exclude_ids.add(entry.task_id)
        except Exception as exc:
            logger.debug("Failed reading run queue snapshot during refresh: %s", exc)
        recovered = reconcile_tasks_with_disk_outputs(
            self.tasks,
            self.cfg,
            exclude_task_ids=exclude_ids,
        )
        if recovered > 0 and not is_busy:
            self._schedule_save_state()
        self._rebuild_table(refresh_fs=True)
        self._refresh_active_preview_now()
        if log_msg is not None:
            self.log(log_msg)
        elif is_busy:
            self.log(
                f"[刷新] 队列运行中，已刷新预览缓存、左侧面板与非运行任务磁盘状态（共同步 {recovered} 项，保留运行中内存状态）。"
            )
        elif has_unsaved_edit:
            self.log(
                f"[刷新] 检测到尚未落盘的界面修改，已保留内存状态并刷新预览缓存与磁盘输出（共同步 {recovered} 项）。"
            )
        return recovered

    def _refresh_workspace(self) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        ImageViewerWidget.clear_preview_cache()
        self._rendered_tab_specs.clear()

        is_busy = self._has_active_or_queued_jobs() or (
            callable(getattr(self.sw_worker, "is_busy_with_builds", None))
            and bool(self.sw_worker.is_busy_with_builds())
        )
        has_unsaved_edit = (
            bool(self._state_dirty)
            or (hasattr(self, "_save_state_timer") and self._save_state_timer.isActive())
            or bool(self._saving_state)
        )
        if is_busy or has_unsaved_edit:
            self._refresh_workspace_live_view(
                is_busy=is_busy,
                has_unsaved_edit=has_unsaved_edit,
            )
            return

        self._wait_for_async_save_state(timeout_s=5.0)
        with self._save_state_lock:
            save_th = self._save_state_thread
        if (
            (save_th is not None and save_th.is_alive())
            or bool(self._state_dirty)
            or bool(self._saving_state)
            or (hasattr(self, "_save_state_timer") and self._save_state_timer.isActive())
        ):
            self._refresh_workspace_live_view(
                is_busy=False,
                has_unsaved_edit=True,
                log_msg="[刷新] 后台状态保存尚未完成，已保留内存状态并刷新预览缓存。",
            )
            return
        reloaded: List[TaskRecord] = []
        try:
            if self._active_package is not None:
                reloaded = self._active_package.load_tasks(reingest_missing_previews=True)
            else:
                sf = self._state_file()
                if not sf.is_file():
                    self._refresh_workspace_live_view(
                        is_busy=False,
                        has_unsaved_edit=False,
                        log_msg="[刷新] 未找到磁盘状态文件，已保留当前列表并刷新预览缓存。",
                    )
                    return
                raw = json.loads(sf.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    raise ValueError("状态文件根节点不是任务列表")
                for item in raw:
                    t = TaskRecord.model_validate(item)
                    if self.cfg.output_layout_mode == "sidecar":
                        try:
                            hydrate_task_from_sidecar(t)
                        except Exception as exc:
                            logger.debug("Sidecar hydrate skipped for %s: %s", t.source_path, exc)
                    reloaded.append(t)
        except Exception as exc:
            self._refresh_workspace_live_view(
                is_busy=False,
                has_unsaved_edit=False,
                log_msg=f"[刷新失败] 读取磁盘状态失败，已保留当前列表：{exc}",
            )
            return

        if not reloaded and self.tasks and not self._user_cleared_all_tasks:
            self._refresh_workspace_live_view(
                is_busy=False,
                has_unsaved_edit=False,
                log_msg="[刷新] 磁盘状态文件为空，已保留当前列表并刷新预览缓存。",
            )
            return

        for t in reloaded:
            _normalize_loaded_task_statuses(t)
        recovered = reconcile_tasks_with_disk_outputs(reloaded, self.cfg)
        self.tasks = reloaded
        self.task_map = {t.task_id: t for t in reloaded}
        self._qa_repair_pending_build.clear()
        if reloaded:
            self._user_cleared_all_tasks = False
        if recovered > 0:
            self._schedule_save_state()
        self._refresh_project_mode_ui(refresh_panel=False)
        self._rebuild_table(refresh_fs=True)
        self._refresh_active_preview_now()
        suffix = f"（同步恢复 {recovered} 项输出）" if recovered else ""
        self.log(f"[刷新] 已从磁盘重新加载 {len(self.tasks)} 项任务并刷新预览缓存{suffix}。")

    def _manual_reconcile_disk_outputs(self) -> None:
        if not self.tasks:
            QMessageBox.information(self, "提示", "当前任务列表为空。")
            return
        exclude = {tid for kind, tid in self._running_jobs if kind == "sw"}
        if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
            exclude.update(self.sw_worker.active_build_task_ids())
        recovered = reconcile_tasks_with_disk_outputs(self.tasks, self.cfg, exclude_task_ids=exclude)
        if recovered > 0:
            self._rebuild_table()
            self._save_state()
            self._schedule_excel_export()
            self.log(f"[状态同步] 已从输出目录自动恢复 {recovered} 项已完成建模的任务状态。")
            QMessageBox.information(self, "同步完成", f"已从输出目录自动恢复 {recovered} 项已完成建模的任务状态。")
        else:
            self.log("[状态同步] 未发现可从输出目录恢复的新已完成任务。")
            QMessageBox.information(self, "同步完成", "未发现可从输出目录恢复的新已完成任务。")

    def _save_state(self):
        self._wait_for_async_save_state(timeout_s=5.0)
        was_dirty = bool(self._state_dirty)
        self._state_dirty = False
        if self._saving_state:
            return
        self._saving_state = True
        try:
            with self._save_state_commit_lock:
                allow_empty = bool(self._user_cleared_all_tasks)
                if self._active_package is not None:
                    self._active_package.save_tasks(self.tasks)
                    if allow_empty and len(self.tasks) == 0:
                        self._user_cleared_all_tasks = False
                else:
                    state_file = self._state_file()
                    if not self.tasks and not allow_empty and not was_dirty:
                        try:
                            existing_sz = state_file.stat().st_size if state_file.is_file() else 0
                        except OSError:
                            existing_sz = 0
                        if existing_sz <= 16:
                            return
                    wrote_ok, protect_msg = _write_folder_state_safely(
                        state_file,
                        self.tasks,
                        allow_empty_overwrite=allow_empty,
                    )
                    if not wrote_ok:
                        self.log(protect_msg)
                    else:
                        if allow_empty and len(self.tasks) == 0:
                            self._user_cleared_all_tasks = False
                        warnings = sync_folder_manifests_for_tasks(
                            self.tasks,
                            output_dir=self.cfg.output_dir,
                            bom_path=self._last_bom_path,
                        )
                        for folder_str, err_msg in warnings:
                            norm_f = os.path.normcase(os.path.abspath(folder_str))
                            if norm_f not in self._warned_readonly_folders:
                                self._warned_readonly_folders.add(norm_f)
                                self.log(f"[目录清单跳过] 无法写入 {folder_str} 的 .bp2sw_folder.json（可能为只读目录）：{err_msg}")
                        if self.cfg.output_layout_mode == "sidecar":
                            sc_warnings = sync_sidecars_for_tasks(self.tasks)
                            for msg in self._format_sidecar_skip_warnings(sc_warnings):
                                self.log(msg)
        except Exception as e:
            try:
                self.log(f"[状态保存失败] {e}")
            except Exception:
                pass
        finally:
            self._saving_state = False

    def _load_folder_mode_state(self) -> None:
        sf = self._state_file()
        if sf.exists():
            try:
                raw = json.loads(sf.read_text(encoding="utf-8"))
                normalized = 0
                for item in raw:
                    t = TaskRecord.model_validate(item)
                    if self.cfg.output_layout_mode == "sidecar" and self._active_package is None:
                        try:
                            hydrate_task_from_sidecar(t)
                        except Exception as exc:
                            logger.debug("Sidecar hydrate skipped for %s: %s", t.source_path, exc)
                    if _normalize_loaded_task_statuses(t):
                        normalized += 1
                    self.tasks.append(t)
                    self.task_map[t.task_id] = t
                if self.tasks:
                    self._user_cleared_all_tasks = False
                recovered = reconcile_tasks_with_disk_outputs(self.tasks, self.cfg)
                self._rebuild_table()
                self._refresh_stop_button_state()
                if recovered > 0:
                    self._schedule_save_state()
                notes: List[str] = []
                if normalized:
                    notes.append(f"已重置 {normalized} 项遗留瞬态状态")
                if recovered:
                    notes.append(f"已从磁盘恢复 {recovered} 项已完成建模状态")
                extra = f"（{'，'.join(notes)}）" if notes else ""
                self.log(f"已恢复上次项目进度：{len(self.tasks)} 张图纸。{extra}")
            except Exception as e:
                self.log(f"加载上次状态跳过: {e}")

    def _load_saved_state(self):
        self._qa_repair_pending_build.clear()
        if self._initial_package_path:
            pkg_path = self._initial_package_path
        elif self._skip_startup_restore:
            self._refresh_project_mode_ui(refresh_panel=False)
            self._refresh_project_panel(refresh_fs=True)
            return
        else:
            pkg_path = (self.cfg.active_package_path or "").strip()
        if pkg_path:
            pkg: Optional[EquipmentProjectPackage] = None
            try:
                pkg = EquipmentProjectPackage(
                    pkg_path,
                    create_if_missing=False,
                    auto_backup_on_open=True,
                    max_backups=self.cfg.max_db_backups,
                    decorate=True,
                )
                loaded = pkg.load_tasks(reingest_missing_previews=True)
            except (ProjectStoreError, OSError) as exc:
                if pkg is not None:
                    try:
                        pkg.close()
                    except Exception:
                        pass
                self.log(f"[项目包打开失败] 无法打开 {pkg_path}：{exc}，已自动回退到文件夹模式。")
                self._restore_standalone_output_scope()
                self._refresh_project_mode_ui(refresh_panel=False)
                self._load_folder_mode_state()
                if not self.tasks:
                    self._refresh_project_panel(refresh_fs=True)
                return

            self._active_package = pkg
            self._enter_package_output_scope(pkg.root, snapshot_standalone=False)
            normalized = 0
            for t in loaded:
                if _normalize_loaded_task_statuses(t):
                    normalized += 1
                self.tasks.append(t)
                self.task_map[t.task_id] = t
            if self.tasks:
                self._user_cleared_all_tasks = False
            bom_p = pkg.resolve_bom_path()
            if bom_p is not None:
                try:
                    self.bom_data = load_bom_excel(str(bom_p))
                    self._last_bom_path = str(bom_p)
                except Exception as exc:
                    self.log(f"[项目包BOM加载警告] {bom_p.name}: {exc}")
            recovered = reconcile_tasks_with_disk_outputs(self.tasks, self.cfg)
            self._rebuild_table()
            self._refresh_project_mode_ui(refresh_panel=False)
            self._refresh_stop_button_state()
            if recovered > 0:
                self._schedule_save_state()
            bk_note = f"，已自动备份至 {pkg.last_auto_backup_path.name}" if pkg.last_auto_backup_path else ""
            notes_l: List[str] = []
            if normalized:
                notes_l.append(f"已重置 {normalized} 项遗留瞬态状态")
            if recovered:
                notes_l.append(f"已从磁盘恢复 {recovered} 项已完成建模状态")
            norm_note = f"（{'，'.join(notes_l)}）" if notes_l else ""
            self.log(f"已打开设备项目包 {pkg.root.name}：恢复 {len(self.tasks)} 张图纸{bk_note}。{norm_note}")
            return

        self._refresh_project_mode_ui(refresh_panel=False)
        self._load_folder_mode_state()
        if not self.tasks:
            self._refresh_project_panel(refresh_fs=True)

    # ------------------------------------------------------------------
    # Project Package (Mode 1) & Folder Mode (Mode 2) Management
    # ------------------------------------------------------------------
    def _flush_pending_persistence_before_switch(
        self,
        *,
        save_state: bool = True,
        flush_excel: bool = True,
    ) -> None:
        """Stop debounced persistence timers and flush or discard pending old-scope writes."""
        self._package_scope_generation += 1
        self._shutdown_archive_worker(timeout_ms=3000)
        if hasattr(self, "_deferred_ui_refresh_timer") and self._deferred_ui_refresh_timer.isActive():
            self._deferred_ui_refresh_timer.stop()
        self._deferred_ui_refresh_fs = False

        self._wait_for_async_save_state(timeout_s=5.0)
        if save_state and self._state_dirty:
            self._save_state()
        else:
            self._state_dirty = False

        if hasattr(self, "_excel_export_timer") and self._excel_export_timer.isActive():
            self._excel_export_timer.stop()

        with self._excel_export_lock:
            excel_th = self._excel_export_thread
        if excel_th is not None and excel_th.is_alive():
            excel_th.join(timeout=2.0)

        with self._excel_export_lock:
            pending = self._excel_pending_snapshot
            was_dirty = self._excel_dirty
            self._excel_pending_snapshot = None
            self._excel_dirty = False
            if flush_excel and pending is None and was_dirty and self.cfg.export_progress_xlsx:
                self._excel_export_seq += 1
                pending = (
                    self._excel_export_seq,
                    [t.model_copy(deep=True) for t in self.tasks],
                    str(Path(self.cfg.output_dir) / "建模与出图进度表.xlsx"),
                )

        if flush_excel and pending is not None and self.cfg.export_progress_xlsx:
            seq, snap_tasks, xlsx_path = pending
            try:
                with self._excel_commit_lock:
                    export_progress_excel(snap_tasks, xlsx_path)
                    with self._excel_export_lock:
                        self._excel_committed_seq = max(self._excel_committed_seq, seq)
            except PermissionError as exc:
                msg = f"切换工作区前刷新进度表 Excel 失败（可能正被占用）: {exc}"
                logger.warning("%s", msg)
                self.log(f"[进度表警告] {msg}")
            except Exception as exc:
                msg = f"切换工作区前刷新进度表 Excel 失败: {exc}"
                logger.warning("%s", msg)
                self.log(f"[进度表警告] {msg}")

    def _close_active_package(self, *, save_first: bool = True) -> None:
        self._package_scope_generation += 1
        self._shutdown_archive_worker(timeout_ms=3000)
        self._wait_for_async_save_state(timeout_s=5.0)
        if self._active_package is None:
            return
        if save_first:
            self._save_state()
        try:
            self._active_package.close()
        except Exception:
            pass
        self._active_package = None

    def create_project_package(
        self,
        pkg_root: Path | str,
        *,
        project_name: str = "",
    ) -> EquipmentProjectPackage:
        """Create a brand-new decorated `.bp2sw` project package and switch to Mode 1."""
        new_pkg = EquipmentProjectPackage(
            pkg_root,
            create_if_missing=True,
            auto_backup_on_open=False,
            max_backups=self.cfg.max_db_backups,
            project_name=project_name,
            decorate=True,
        )
        self._flush_pending_persistence_before_switch(save_state=True, flush_excel=True)
        self._close_active_package(save_first=True)
        self._active_package = new_pkg
        self._enter_package_output_scope(new_pkg.root, snapshot_standalone=True)
        self.tasks.clear()
        self.task_map.clear()
        self._user_cleared_all_tasks = False
        self.bom_data.clear()
        self._last_bom_path = ""
        self._spec_valid_cache.clear()
        self._pending_reanalyze_snapshots.clear()
        self._qa_repair_pending_build.clear()
        self.current_task_id = None
        self._panel_filter_kind = "all"
        self._panel_filter_value = ""
        self._reset_table_sort_state()
        new_pkg.save_tasks(self.tasks)
        self._rebuild_table()
        self._refresh_project_mode_ui(refresh_panel=False)
        self.log(f"已新建并切换到设备项目包：{new_pkg.root}")
        return new_pkg

    def open_project_package(
        self,
        pkg_root: Path | str,
        *,
        auto_backup: bool = True,
    ) -> EquipmentProjectPackage:
        """Validate and open an existing `.bp2sw` project package, restoring tasks & BOM."""
        target_root = Path(pkg_root).resolve()
        active_key = (
            os.path.normcase(canonicalize_path(self._active_package.root))
            if self._active_package is not None
            else ""
        )
        target_key = os.path.normcase(canonicalize_path(target_root))
        if active_key and target_key and active_key == target_key:
            self.cfg.record_recent_package(target_root)
            self._save_cfg()
            self._refresh_project_panel()
            return self._active_package
        new_pkg = EquipmentProjectPackage(
            target_root,
            create_if_missing=False,
            auto_backup_on_open=auto_backup,
            max_backups=self.cfg.max_db_backups,
            decorate=True,
        )
        try:
            loaded = new_pkg.load_tasks(reingest_missing_previews=True)
        except Exception:
            try:
                new_pkg.close()
            except Exception:
                pass
            raise

        self._flush_pending_persistence_before_switch(save_state=True, flush_excel=True)
        self._close_active_package(save_first=True)
        self._active_package = new_pkg
        self._enter_package_output_scope(new_pkg.root, snapshot_standalone=True)
        self.tasks.clear()
        self.task_map.clear()
        self._user_cleared_all_tasks = False
        self.bom_data.clear()
        self._last_bom_path = ""
        self._spec_valid_cache.clear()
        self._pending_reanalyze_snapshots.clear()
        self._qa_repair_pending_build.clear()
        self.current_task_id = None
        self._panel_filter_kind = "all"
        self._panel_filter_value = ""
        self._reset_table_sort_state()

        for t in loaded:
            _normalize_loaded_task_statuses(t)
            self.tasks.append(t)
            self.task_map[t.task_id] = t
        if self.tasks:
            self._user_cleared_all_tasks = False
        bom_p = new_pkg.resolve_bom_path()
        if bom_p is not None:
            try:
                self.bom_data = load_bom_excel(str(bom_p))
                self._last_bom_path = str(bom_p)
            except Exception as exc:
                self.log(f"[项目包BOM加载警告] {bom_p.name}: {exc}")

        self._rebuild_table()
        self._refresh_project_mode_ui(refresh_panel=False)
        bk_note = f"（已自动备份：{new_pkg.last_auto_backup_path.name}）" if new_pkg.last_auto_backup_path else ""
        self.log(f"已打开设备项目包：{new_pkg.root.name}（共 {len(self.tasks)} 张图纸）{bk_note}")
        return new_pkg

    def pack_current_tasks_to_package(
        self,
        pkg_root: Path | str,
        *,
        project_name: str = "",
    ) -> EquipmentProjectPackage:
        """Pack current tasks, source drawings, specs, BOM, and artifacts into a new `.bp2sw` package."""
        target_root = Path(pkg_root).resolve()
        new_pkg = EquipmentProjectPackage(
            target_root,
            create_if_missing=True,
            auto_backup_on_open=False,
            max_backups=self.cfg.max_db_backups,
            project_name=project_name,
            decorate=True,
        )
        packed_tasks = [t.model_copy(deep=True) for t in self.tasks]
        new_bom_path = self._last_bom_path
        try:
            # Snapshot original source folders before rewriting task paths
            snaps_by_dir: Dict[str, Dict[str, Dict]] = {}
            for t in packed_tasks:
                orig_src = t.source_path or t.image_path
                if orig_src and os.path.isfile(orig_src):
                    p_src = Path(orig_src)
                    parent_s = str(p_src.parent)
                    if not t.file_md5:
                        try:
                            t.file_md5, t.file_size, t.file_mtime_ns = compute_file_md5(p_src)
                        except OSError:
                            pass
                    snaps_by_dir.setdefault(parent_s, {})[p_src.name] = {
                        "file_md5": t.file_md5,
                        "file_size": t.file_size,
                        "mtime_ns": t.file_mtime_ns,
                        "drawing_number": t.drawing_number,
                        "part_name": t.part_name,
                    }
            for folder_s, fmap in snaps_by_dir.items():
                new_pkg.save_folder_snapshot(folder_s, fmap, bom_path=self._last_bom_path, merge_existing=True)

            copied_sources = 0
            cad_cache_dir = new_pkg.root / "_cad_cache"
            previews_dir = new_pkg.root / "_previews"
            for t in packed_tasks:
                orig_src = t.source_path or t.image_path
                if orig_src and os.path.isfile(orig_src):
                    dst_src, md5_h, sz, m_ns, did_copy = new_pkg.import_source_file(
                        orig_src,
                        source_group=t.source_group,
                        file_md5=t.file_md5,
                    )
                    if did_copy:
                        copied_sources += 1
                    was_same_image = bool(t.image_path) and os.path.normcase(os.path.abspath(t.image_path)) == os.path.normcase(os.path.abspath(orig_src))
                    was_same_dxf = bool(t.dxf_path) and os.path.normcase(os.path.abspath(t.dxf_path)) == os.path.normcase(os.path.abspath(orig_src))
                    t.source_path = str(dst_src)
                    t.file_md5 = md5_h
                    t.file_size = sz
                    t.file_mtime_ns = m_ns
                    if t.source_kind == "image" or was_same_image:
                        t.image_path = str(dst_src)
                    elif t.image_path and os.path.isfile(t.image_path):
                        c_img = new_pkg.copy_artifact_into_package(t.image_path, cad_cache_dir)
                        if c_img is not None:
                            t.image_path = str(c_img)
                    if was_same_dxf:
                        t.dxf_path = str(dst_src)
                    elif t.dxf_path and os.path.isfile(t.dxf_path):
                        c_dxf = new_pkg.copy_artifact_into_package(t.dxf_path, cad_cache_dir)
                        if c_dxf is not None:
                            t.dxf_path = str(c_dxf)

                for attr, subdir, use_grp in (
                    ("part_path", new_pkg.parts_dir, True),
                    ("step_path", new_pkg.parts_dir, True),
                    ("drawing_path", new_pkg.drawings_dir, True),
                    ("pdf_path", new_pkg.drawings_dir, True),
                    ("dwg_path", new_pkg.drawings_dir, True),
                    ("preview_3d_path", previews_dir, False),
                    ("preview_drw_path", previews_dir, False),
                ):
                    val = getattr(t, attr, "")
                    if val and os.path.isfile(val):
                        copied_art = new_pkg.copy_artifact_into_package(
                            val,
                            subdir,
                            source_group=t.source_group if use_grp else "",
                        )
                        if copied_art is not None:
                            setattr(t, attr, str(copied_art))

            bom_src = self._last_bom_path
            if (not bom_src or not os.path.isfile(bom_src)) and self._active_package is not None:
                prev_bom = self._active_package.resolve_bom_path()
                if prev_bom is not None:
                    bom_src = str(prev_bom)
            if bom_src and os.path.isfile(bom_src):
                dst_bom, _bmd5, _bsz = new_pkg.import_bom_file(bom_src)
                new_bom_path = str(dst_bom)

            spec_map = new_pkg.save_tasks(packed_tasks)
        except Exception:
            try:
                new_pkg.close()
            except Exception:
                pass
            raise

        self._flush_pending_persistence_before_switch(save_state=False, flush_excel=True)
        self.tasks = packed_tasks
        self.task_map = {t.task_id: t for t in self.tasks}
        if self.tasks:
            self._user_cleared_all_tasks = False
        self._last_bom_path = new_bom_path
        self._spec_valid_cache.clear()
        self._qa_repair_pending_build.clear()
        self._close_active_package(save_first=False)
        self._active_package = new_pkg
        self._enter_package_output_scope(new_pkg.root, snapshot_standalone=True)
        self._reset_table_sort_state()
        self._rebuild_table()
        self._refresh_project_mode_ui(refresh_panel=False)
        self.log(
            f"已将当前 {len(self.tasks)} 项任务打包至设备项目包 {new_pkg.root.name} "
            f"（复制原图 {copied_sources} 份，同步规格 JSON {len(spec_map)} 份）。"
        )
        return new_pkg

    def switch_to_folder_mode(self) -> None:
        """Close the active `.bp2sw` package, restore standalone output dir, and return to Folder Mode."""
        if self._active_package is None:
            return
        old_name = self._active_package.root.name
        self._flush_pending_persistence_before_switch(save_state=True, flush_excel=True)
        self._close_active_package(save_first=True)
        self._restore_standalone_output_scope()
        self.tasks.clear()
        self.task_map.clear()
        self._user_cleared_all_tasks = False
        self.bom_data.clear()
        self._last_bom_path = ""
        self._spec_valid_cache.clear()
        self._pending_reanalyze_snapshots.clear()
        self._qa_repair_pending_build.clear()
        self.current_task_id = None
        self._panel_filter_kind = "all"
        self._panel_filter_value = ""
        self._reset_table_sort_state()
        self._refresh_project_mode_ui(refresh_panel=False)
        self._load_folder_mode_state()
        if not self.tasks:
            self._rebuild_table()
        self.log(f"已退出设备项目包 ({old_name})，切换回文件夹模式 (.bp2sw_folder.json)。")

    def accept_modified_task(self, tid: str) -> bool:
        """Accept preserved old spec/script for a task whose file MD5 changed and persist immediately."""
        t = self.task_map.get(tid)
        if t is None:
            return False
        if not accept_modified_task_spec(t):
            return False
        self._refresh_task_row(tid)
        self.log(f"[{t.drawing_number}] 已确认沿用旧规格并更新文件 MD5（{t.file_md5[:10]}）。")
        return True

    def _prompt_new_package_location(self, title: str, default_name: str) -> Optional[Tuple[Path, str]]:
        parent_dir = QFileDialog.getExistingDirectory(self, "选择设备项目包存放目录", self.cfg.last_import_dir)
        if not parent_dir:
            return None
        name, ok = QInputDialog.getText(
            self,
            title,
            "请输入设备/项目名称（将创建 <名称>.bp2sw 项目包文件夹）：",
            text=default_name,
        )
        if not ok or not name.strip():
            return None
        pkg_root = Path(parent_dir) / ensure_package_dir_name(name.strip())
        if pkg_root.exists() and is_project_package_dir(pkg_root):
            QMessageBox.warning(
                self,
                "项目包已存在",
                f"目标路径已存在有效项目包：\n{pkg_root}\n\n请改用【打开设备项目包】或输入新名称。",
            )
            return None
        self.cfg.last_import_dir = parent_dir
        self._save_cfg()
        return pkg_root, name.strip()

    def _ui_create_project_package(self, *, offer_import_prompt: bool = True) -> bool:
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再切换项目包。")
            return False
        res = self._prompt_new_package_location("新建设备项目包", self.cfg.machine_model_default or "新设备项目")
        if res is None:
            return False
        pkg_root, name = res
        try:
            self.create_project_package(pkg_root, project_name=name)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "新建项目包失败", str(exc))
            return False

        if offer_import_prompt:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("项目包已创建 — 是否立即导入图纸？")
            box.setText(
                f"已创建设备项目包 {pkg_root.name}。\n\n"
                "接下来导入的图纸将自动复制归档到包内 00_原始图纸_Sources\\，"
                "原目录文件保持不变。是否立即导入图纸？"
            )
            btn_folder = box.addButton("导入文件夹（推荐）", QMessageBox.ButtonRole.AcceptRole)
            btn_files = box.addButton("导入单张/多张文件", QMessageBox.ButtonRole.ActionRole)
            btn_later = box.addButton("稍后手动导入", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_folder)
            box.setEscapeButton(btn_later)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_folder:
                self._import_folder()
            elif clicked == btn_files:
                self._import_files()
        return True

    def _ui_open_recent_package(self, pkg_path: str) -> None:
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再打开其他项目包。")
            return
        cleaned = (pkg_path or "").strip()
        canon_path = canonicalize_path(cleaned) if cleaned else ""
        if not canon_path or not is_project_package_dir(Path(canon_path)):
            QMessageBox.warning(
                self,
                "项目包不可用",
                f"所选最近项目包已不存在或缺少项目数据库：\n{cleaned}",
            )
            target_key = os.path.normcase(canon_path) if canon_path else ""
            if target_key:
                self.cfg.recent_packages = [
                    p
                    for p in self.cfg.recent_packages
                    if os.path.normcase(canonicalize_path(p)) != target_key
                ]
                self._save_cfg()
                self._refresh_project_panel()
            return
        try:
            self.open_project_package(canon_path)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "打开项目包失败", str(exc))

    def open_workspace_wizard(self) -> Optional[str]:
        """Open the Workspace & Import Mode Wizard and dispatch the user's selected workflow."""
        dlg = WorkspaceWizardDialog(
            active_package_path=str(self._active_package.root) if self._active_package is not None else "",
            active_task_count=len(self.tasks),
            recent_packages=self.cfg.recent_packages,
            show_on_startup=self.cfg.show_startup_wizard,
            standalone_output_dir=(
                self.cfg.standalone_output_dir
                if self._active_package is not None
                else self.cfg.output_dir
            ),
            parent=self,
            palette=self._theme_palette,
        )
        try:
            dlg.exec()
            new_show = dlg.show_on_startup()
            if new_show != self.cfg.show_startup_wizard:
                self.cfg.show_startup_wizard = new_show
                self._save_cfg()
            action = dlg.selected_action
            recent_path = dlg.selected_recent_path
        finally:
            dlg.deleteLater()

        if not action:
            return None
        if action == "continue":
            return action
        if action == "new_package_import":
            if self._ui_create_project_package(offer_import_prompt=False):
                self._import_folder()
            return action
        if action == "new_package_empty":
            self._ui_create_project_package(offer_import_prompt=False)
            return action
        if action == "open_package":
            self._ui_open_project_package()
            return action
        if action == "open_recent":
            self._ui_open_recent_package(recent_path)
            return action
        if action in ("temp_import_folder", "temp_import_files", "temp_enter"):
            if self._active_package is not None:
                if self._has_active_or_queued_jobs():
                    QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再切换模式。")
                    return action
                self.switch_to_folder_mode()
            if action == "temp_import_folder":
                self._import_folder()
            elif action == "temp_import_files":
                self._import_files()
            return action
        return action

    def _should_auto_show_startup_wizard(self) -> bool:
        return (
            bool(self.cfg.show_startup_wizard)
            and not self._closing
            and not self.embedded_in_shell
            and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen"
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._startup_wizard_checked:
            self._startup_wizard_checked = True
            if self._should_auto_show_startup_wizard():
                QTimer.singleShot(120, self._maybe_show_startup_wizard)

    def _maybe_show_startup_wizard(self) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        if self._should_auto_show_startup_wizard() and self.isVisible():
            self.open_workspace_wizard()

    def _ui_open_project_package(self) -> None:
        if not self.embedded_in_shell and self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再打开其他项目包。")
            return
        folder = QFileDialog.getExistingDirectory(self, "选择设备项目包文件夹 (.bp2sw)", self.cfg.last_import_dir)
        if not folder:
            return
        if self.embedded_in_shell:
            self.open_project_in_new_tab_requested.emit(folder)
            return
        try:
            self.open_project_package(folder)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "打开项目包失败", str(exc))

    def _ui_pack_current_to_package(self) -> None:
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再打包项目包。")
            return
        default_name = (
            self._active_package.package_name + "_副本"
            if self._active_package is not None
            else (self.cfg.machine_model_default or "设备图纸包")
        )
        res = self._prompt_new_package_location("打包为设备项目包", default_name)
        if res is None:
            return
        pkg_root, name = res
        try:
            self.pack_current_tasks_to_package(pkg_root, project_name=name)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "打包项目包失败", str(exc))

    def _open_active_package_folder(self) -> None:
        if self._active_package is None:
            return
        self._open_path_external(str(self._active_package.root), "当前设备项目包文件夹")

    def _ui_export_package_zip(self) -> None:
        if self._active_package is None:
            return
        self._save_state()
        default_zip = str(self._active_package.root.parent / f"{self._active_package.package_name}.zip")
        dest, _ = QFileDialog.getSaveFileName(self, "导出项目包压缩档 (.zip)", default_zip, "ZIP Archive (*.zip)")
        if not dest:
            return
        try:
            out_zip = self._active_package.export_zip(dest)
            self.log(f"已导出设备项目包压缩档：{out_zip}")
            QMessageBox.information(self, "导出成功", f"项目包压缩档已保存至：\n{out_zip}")
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def _ui_merge_project_package(self) -> None:
        if self._active_package is None:
            return
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再合并项目包。")
            return
        other = QFileDialog.getExistingDirectory(self, "选择待合并的外部项目包 (.bp2sw)", self.cfg.last_import_dir)
        if not other:
            return
        self._save_state()
        try:
            report = self._active_package.merge_from(other, auto_backup=True, max_backups=self.cfg.max_db_backups)
            loaded = self._active_package.load_tasks(reingest_missing_previews=True)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "合并失败", str(exc))
            return

        for t in loaded:
            _normalize_loaded_task_statuses(t)
        self.tasks = loaded
        self.task_map = {t.task_id: t for t in self.tasks}
        if self.tasks:
            self._user_cleared_all_tasks = False
        self._spec_valid_cache.clear()
        self._pending_reanalyze_snapshots.clear()
        self._qa_repair_pending_build.clear()
        bom_p = self._active_package.resolve_bom_path()
        if bom_p is not None:
            try:
                self.bom_data = load_bom_excel(str(bom_p))
                self._last_bom_path = str(bom_p)
            except Exception as exc:
                self.log(f"[项目包BOM加载警告] {bom_p.name}: {exc}")
        self._reset_table_sort_state()
        self._rebuild_table()
        msg = (
            f"合并完成：新增 {report.added} 项 | 更新 {report.updated} 项 | "
            f"跳过 {report.skipped} 项 | 复制文件 {report.files_copied} 份"
        )
        if report.backup_path:
            msg += f"\n（合并前已自动备份至：{report.backup_path.name}）"
        self.log(f"[项目包合并] {msg}")
        QMessageBox.information(self, "项目包合并完成", msg)

    def _ui_backup_package_now(self) -> None:
        if self._active_package is None:
            return
        self._save_state()
        try:
            bk = self._active_package.create_backup(max_backups=self.cfg.max_db_backups)
            self._refresh_project_panel()
            self.log(f"[本地备份] 已创建数据库备份：{bk.name}")
            QMessageBox.information(self, "备份成功", f"已创建项目数据库备份：\n{bk}")
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "备份失败", str(exc))

    def _ui_restore_package_backup(self) -> None:
        if self._active_package is None:
            return
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再恢复备份。")
            return
        backups = self._active_package.list_backups()
        if not backups:
            QMessageBox.information(self, "暂无本地备份", "当前项目包尚未生成任何本地数据库备份。")
            return
        dlg = RestoreBackupDialog(backups, parent=self, palette=self._theme_palette)
        try:
            if not dlg.exec():
                return
            chosen = dlg.selected_backup()
        finally:
            dlg.deleteLater()
        if chosen is None:
            return
        self._flush_pending_persistence_before_switch(save_state=False, flush_excel=False)
        try:
            safety = self._active_package.restore_from_backup(chosen.path, max_backups=self.cfg.max_db_backups)
            loaded = self._active_package.load_tasks(reingest_missing_previews=True)
        except (ProjectStoreError, OSError) as exc:
            QMessageBox.warning(self, "恢复备份失败", str(exc))
            return
        for t in loaded:
            _normalize_loaded_task_statuses(t)
        self.tasks = loaded
        self.task_map = {t.task_id: t for t in self.tasks}
        if self.tasks:
            self._user_cleared_all_tasks = False
        self._spec_valid_cache.clear()
        self._pending_reanalyze_snapshots.clear()
        self._qa_repair_pending_build.clear()
        self.bom_data.clear()
        self._last_bom_path = ""
        bom_p = self._active_package.resolve_bom_path()
        if bom_p is not None:
            try:
                self.bom_data = load_bom_excel(str(bom_p))
                self._last_bom_path = str(bom_p)
            except Exception as exc:
                self.log(f"[项目包BOM加载警告] {bom_p.name}: {exc}")
        self._reset_table_sort_state()
        self._rebuild_table()
        self.log(f"[备份恢复] 已从 {chosen.filename} 恢复项目数据库（恢复前安全备份：{safety.name}）。")
        QMessageBox.information(
            self,
            "恢复成功",
            f"已从备份 {chosen.filename} 恢复项目数据库（当前共 {len(self.tasks)} 项）。\n恢复前安全备份：{safety.name}",
        )

    def _open_package_backup_folder(self) -> None:
        if self._active_package is None:
            return
        self._active_package.backup_dir.mkdir(parents=True, exist_ok=True)
        self._open_path_external(str(self._active_package.backup_dir), "项目数据库备份目录")

    def _ui_switch_to_folder_mode(self) -> None:
        if self._active_package is None:
            return
        if self._has_active_or_queued_jobs():
            QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再切换模式。")
            return
        self.switch_to_folder_mode()

    def _show_reconciliation_report_dialog(self) -> None:
        dlg = ReconciliationReportDialog(
            self._last_reconciliation_report,
            parent=self,
            palette=self._theme_palette,
        )
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _notify_missing_drawings(self, report: ReconciliationReport) -> None:
        if not report.missing_files or self._closing:
            return
        preview_lines = [
            f"- {item.filename} ({item.drawing_number or '未识别图号'}) [{item.folder}]"
            for item in report.missing_files[:8]
        ]
        if len(report.missing_files) > 8:
            preview_lines.append(f"... 共 {len(report.missing_files)} 份缺失图纸")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("检测到缺失图纸")
        box.setText(
            f"本次导入检测到 {len(report.missing_files)} 份历史记录中的图纸在原目录已缺失：\n\n"
            + "\n".join(preview_lines)
        )
        btn_view = box.addButton("查看完整比对报告", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("知道了", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == btn_view:
            self._show_reconciliation_report_dialog()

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
                self._user_cleared_all_tasks = False
                self._rebuild_table()

            val = validate_blueprint_spec(res.spec)
            t.spec_json = res.spec.model_dump_json(indent=2)
            t.rotation_deg = res.applied_rotation_deg
            t.drawing_number = resolve_best_drawing_no(
                res.spec.drawing_number,
                t.drawing_number,
                t.source_path,
                t.image_path,
            )
            t.part_name = res.spec.part_name or t.part_name
            t.material = res.spec.material or t.material
            if res.spec.blueprint_weight_kg is not None:
                t.bom_weight_kg = res.spec.blueprint_weight_kg
            if res.custom_script:
                t.custom_script = res.custom_script
            t.calculated_mass_kg = val.estimated_mass_kg
            t.mass_diff_pct = val.mass_diff_pct
            if is_non_part_spec(res.spec):
                status, notes, _v = _classify_analyzed_spec(res.spec, val=val)
                t.analyze_status = status
                t.notes = notes
            else:
                all_warns = list(res.spec.warnings) + list(val.warnings)
                t.analyze_status = "完成(AGY)" if not all_warns else "待复核(AGY)"
                t.notes = "；".join(all_warns) if all_warns else f"AGY识别完成({res.spec.category})"
            is_np = _sync_task_non_part_status(t, res.spec)
            t.previous_md5 = ""
            t.previous_spec_json = ""
            t.previous_custom_script = ""
            if t.file_md5:
                t.md5_state = "exact"
            self._refresh_task_row(t.task_id)
            if is_np:
                self.log(f"[Antigravity并发回传] {t.drawing_number} {t.part_name} -> 非零件图，已跳过 3D 建模（{t.notes}）")
            else:
                self.log(
                    f"[Antigravity并发回传] {t.drawing_number} {t.part_name} | 类别={res.spec.category} | 理论重={val.estimated_mass_kg}kg"
                )

            # Auto-trigger SolidWorks queue if user opted into streaming pipeline!
            if self.cfg.auto_build_sw_after_analyze and not is_np:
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
    def _apply_filename_non_part_rule(self, task: TaskRecord) -> bool:
        """Auto-mark unambiguous non-part drawings by filename when enabled and no cached spec exists."""
        if not self.cfg.auto_skip_non_part_by_filename:
            return False
        if (task.spec_json or "").strip():
            return False
        if task.manual_non_part:
            return False
        src = task.source_path or task.image_path
        matched, reason = detect_non_part_filename(src)
        if not matched:
            return False
        task.manual_non_part = True
        task.analyze_status = "已跳过(非零件图)"
        task.sw_status = SW_STATUS_SKIPPED
        task.qa_status = SW_STATUS_SKIPPED
        existing_notes = (task.notes or "").strip()
        task.notes = f"{reason}；{existing_notes}" if (existing_notes and reason not in existing_notes) else reason
        self._default_unchecked_task_ids.add(task.task_id)
        self._auto_filename_skipped_ids.add(task.task_id)
        return True

    def _reconcile_and_commit_imported_tasks(
        self,
        batch_tasks: List[TaskRecord],
        *,
        scanned_dirs: Optional[Sequence[str]] = None,
        already_in_tasks: bool = False,
        extra_modified: Optional[List[ReconcileModifiedItem]] = None,
    ) -> ReconciliationReport:
        auto_guessed_ids: Set[str] = {
            t.task_id for t in batch_tasks if t.task_id in self._auto_filename_skipped_ids
        }
        for t in batch_tasks:
            if t.task_id in auto_guessed_ids:
                # Clear speculative filename flag before reconciliation so cached manifest/package
                # manual_non_part (True or False) hydrates authoritatively.
                t.manual_non_part = False

        report = reconcile_imported_tasks(
            batch_tasks,
            active_package=self._active_package,
            scanned_dirs=scanned_dirs,
            existing_tasks=self.tasks,
        )
        if extra_modified:
            report.modified_files = list(extra_modified) + list(report.modified_files)
        self._last_reconciliation_report = report

        auto_skipped_cnt = 0
        for t in batch_tasks:
            was_auto_guessed = t.task_id in auto_guessed_ids
            self._auto_filename_skipped_ids.discard(t.task_id)
            has_cached_part_spec = bool((t.spec_json or "").strip()) and not is_non_part_spec(t.get_spec())
            if was_auto_guessed and has_cached_part_spec and not t.manual_non_part:
                if t.sw_status == SW_STATUS_SKIPPED:
                    t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
                if t.qa_status == SW_STATUS_SKIPPED:
                    t.qa_status = "未质检"
                self._default_unchecked_task_ids.discard(t.task_id)
                existing_row = self._find_task_row(t.task_id)
                if existing_row >= 0:
                    chk_item = self.tbl.item(existing_row, 0)
                    if chk_item is not None and chk_item.checkState() == Qt.CheckState.Unchecked:
                        prev_pop = self._populating_table
                        prev_blk = self.tbl.blockSignals(True)
                        self._populating_table = True
                        try:
                            chk_item.setCheckState(Qt.CheckState.Checked)
                        finally:
                            self.tbl.blockSignals(prev_blk)
                            self._populating_table = prev_pop
            elif t.manual_non_part:
                if not has_completed_sw_artifacts(t):
                    if not (t.spec_json or "").strip() and "跳过" not in (t.analyze_status or ""):
                        t.analyze_status = "已跳过(非零件图)"
                    t.sw_status = SW_STATUS_SKIPPED
                    t.qa_status = SW_STATUS_SKIPPED
                self._default_unchecked_task_ids.add(t.task_id)
            elif self._apply_filename_non_part_rule(t):
                self._auto_filename_skipped_ids.discard(t.task_id)
                auto_skipped_cnt += 1
        if auto_skipped_cnt:
            self.log(f"[非零件图预筛] 已按文件名自动标记跳过 {auto_skipped_cnt} 份非零件图（右键可恢复按零件处理）。")

        if not already_in_tasks:
            for t in batch_tasks:
                self.tasks.append(t)
                self.task_map[t.task_id] = t
            if self.tasks:
                self._user_cleared_all_tasks = False

        if self._active_package is not None and batch_tasks:
            batch_ids = {t.task_id for t in batch_tasks}
            pre_existing = [t for t in self.tasks if t.task_id not in batch_ids]

            snaps_by_dir: Dict[str, Dict[str, Dict]] = {}
            for t in batch_tasks:
                orig_src = t.source_path or t.image_path
                if not orig_src or not os.path.isfile(orig_src):
                    continue
                p_src = Path(orig_src)
                if not p_src.resolve().is_relative_to(self._active_package.root):
                    snaps_by_dir.setdefault(str(p_src.parent), {})[p_src.name] = {
                        "file_md5": t.file_md5,
                        "file_size": t.file_size,
                        "mtime_ns": t.file_mtime_ns,
                        "drawing_number": t.drawing_number,
                        "part_name": t.part_name,
                    }
            for folder_s, fmap in snaps_by_dir.items():
                self._active_package.save_folder_snapshot(
                    folder_s,
                    fmap,
                    bom_path=self._last_bom_path,
                    merge_existing=True,
                )

            drop_dup_ids: Set[str] = set()
            copied_count = 0
            for t in batch_tasks:
                orig_src = t.source_path or t.image_path
                orig_name_low = Path(orig_src).name.lower() if orig_src else ""
                norm_dno = normalize_drawing_no(t.drawing_number)

                # Copy source file into package first
                if orig_src and os.path.isfile(orig_src):
                    try:
                        was_same_img = bool(t.image_path) and os.path.normcase(os.path.abspath(t.image_path)) == os.path.normcase(os.path.abspath(orig_src))
                        was_same_dxf = bool(t.dxf_path) and os.path.normcase(os.path.abspath(t.dxf_path)) == os.path.normcase(os.path.abspath(orig_src))
                        copied, md5_h, sz, m_ns, _did_copy = self._active_package.import_source_file(
                            orig_src,
                            source_group=t.source_group,
                            file_md5=t.file_md5,
                        )
                        if _did_copy:
                            copied_count += 1
                        t.source_path = str(copied)
                        t.file_md5 = md5_h
                        t.file_size = sz
                        t.file_mtime_ns = m_ns
                        if t.source_kind == "image" or was_same_img:
                            t.image_path = str(copied)
                        if was_same_dxf:
                            t.dxf_path = str(copied)
                    except (ProjectStoreError, OSError) as exc:
                        self.log(f"[项目包复制源图失败] {Path(orig_src).name}: {exc}")

                # Avoid duplicate rows when re-importing external files already tracked in active package
                if t.md5_state != "modified":
                    norm_src = os.path.normcase(os.path.abspath(t.source_path)) if t.source_path else ""
                    dup = next(
                        (
                            ex
                            for ex in pre_existing
                            if (t.file_md5 and ex.file_md5 == t.file_md5 and ex.source_group == t.source_group)
                            or (
                                norm_src
                                and ex.source_path
                                and os.path.normcase(os.path.abspath(ex.source_path)) == norm_src
                            )
                        ),
                        None,
                    )
                    if dup is not None:
                        if not (dup.spec_json or "").strip() and (t.spec_json or "").strip():
                            dup.spec_json = t.spec_json
                            if t.custom_script:
                                dup.custom_script = t.custom_script
                            dup.rotation_deg = t.rotation_deg
                            dup.analyze_status = t.analyze_status
                            dup.md5_state = t.md5_state
                            dup.notes = t.notes
                            if not dup.part_name and t.part_name:
                                dup.part_name = t.part_name
                            if not dup.material and t.material:
                                dup.material = t.material
                        drop_dup_ids.add(t.task_id)
                        continue
                elif t.md5_state == "modified" and t.previous_md5:
                    existing_target = next(
                        (
                            ex
                            for ex in pre_existing
                            if ex.file_md5 == t.previous_md5
                            and (
                                (orig_name_low and Path(ex.source_path or ex.image_path).name.lower() == orig_name_low)
                                or (norm_dno and normalize_drawing_no(ex.drawing_number) == norm_dno)
                            )
                        ),
                        None,
                    )
                    if existing_target is not None:
                        existing_target.source_path = t.source_path
                        existing_target.image_path = t.image_path
                        existing_target.dxf_path = t.dxf_path
                        existing_target.file_md5 = t.file_md5
                        existing_target.file_size = t.file_size
                        existing_target.file_mtime_ns = t.file_mtime_ns
                        existing_target.md5_state = "modified"
                        existing_target.previous_md5 = t.previous_md5
                        existing_target.previous_spec_json = t.previous_spec_json
                        existing_target.previous_custom_script = t.previous_custom_script
                        existing_target.analyze_status = t.analyze_status
                        existing_target.notes = t.notes
                        drop_dup_ids.add(t.task_id)

            if drop_dup_ids:
                self.tasks = [x for x in self.tasks if x.task_id not in drop_dup_ids]
                for did in drop_dup_ids:
                    self.task_map.pop(did, None)

            self.log(
                f"[项目包归档] 已将 {copied_count} 份原图复制归档至 "
                f"{self._active_package.root.name}\\00_原始图纸_Sources\\（当前包内共 {len(self.tasks)} 项图纸）。"
            )
        elif batch_tasks:
            self.log(
                f"[临时导入] 已关联 {len(batch_tasks)} 份原图（保留原地不复制，已同步 .bp2sw_folder.json）。"
            )

        if batch_tasks or extra_modified or report.missing_files or report.moved_files:
            self._rebuild_table()
            self._save_state()

        if report.has_findings():
            self.log(f"[MD5比对] {report.summary_line()}")
        if report.missing_files:
            for m in report.missing_files:
                self.log(f"[缺失图纸] {m.filename} (图号={m.drawing_number or '-'}, 原目录={m.folder})")
            self._notify_missing_drawings(report)

        dup_report = self._refresh_duplicate_report()
        surviving_batch_ids = {t.task_id for t in batch_tasks if t.task_id in self.task_map}
        if surviving_batch_ids and (surviving_batch_ids & dup_report.all_involved_task_ids):
            self.log(
                f"[图纸查重] {dup_report.summary_line()}，"
                "可在左侧【疑似重复图纸】或【工具 -> 图纸查重与去重】中一键复用规格或去重以节省费用与建模时间。"
            )
        return report

    def _add_image_paths(
        self,
        paths: List[str],
        *,
        source_groups: Optional[Dict[str, str]] = None,
        scanned_dirs: Optional[Sequence[str]] = None,
    ):
        existing_by_source: Dict[str, TaskRecord] = {}
        for t in self.tasks:
            src_k = t.source_path or t.image_path
            if src_k:
                existing_by_source[os.path.normcase(os.path.abspath(src_k))] = t
        norm_groups: Dict[str, str] = {}
        if source_groups:
            for k, v in source_groups.items():
                if k:
                    norm_groups[os.path.normcase(os.path.abspath(k))] = v

        new_items: List[Tuple[str, str]] = []
        in_place_modified: List[ReconcileModifiedItem] = []
        seen_in_batch: Set[str] = set()
        for p in paths:
            ap = os.path.abspath(p)
            key = os.path.normcase(ap)
            if key in seen_in_batch:
                continue
            seen_in_batch.add(key)

            if key in existing_by_source:
                ex = existing_by_source[key]
                if os.path.isfile(ap):
                    try:
                        new_md5, new_size, new_mtime_ns = compute_file_md5(ap)
                    except OSError:
                        continue
                    if not ex.file_md5:
                        ex.file_md5 = new_md5
                        ex.file_size = new_size
                        ex.file_mtime_ns = new_mtime_ns
                    elif new_md5 != ex.file_md5:
                        old_md5 = ex.file_md5
                        if Path(ap).suffix.lower() not in RASTER_EXTS:
                            try:
                                ing = ingest_source_file(ap, self.cfg.output_dir)
                                ex.image_path = ing.render_png_path
                                ex.source_kind = ing.source_kind
                                if ing.dxf_path:
                                    ex.dxf_path = ing.dxf_path
                                if ing.vector_summary:
                                    ex.vector_summary = ing.vector_summary
                            except Exception as exc:
                                self.log(f"[重解析修改图纸失败] {Path(ap).name}: {exc}")
                        ex.file_size = new_size
                        ex.file_mtime_ns = new_mtime_ns
                        if (ex.spec_json or "").strip() or (ex.custom_script or "").strip():
                            if ex.md5_state != "modified":
                                ex.previous_md5 = old_md5
                                ex.previous_spec_json = ex.spec_json
                                ex.previous_custom_script = ex.custom_script
                            ex.file_md5 = new_md5
                            ex.md5_state = "modified"
                            ex.analyze_status = "待复核(MD5变化)"
                            ex.notes = (
                                "图纸文件MD5已变化（可能为改版或仅重存），已保留旧规格与脚本；"
                                "右键可选择【沿用旧规格并更新MD5】或【重新AI识图】"
                            )
                            in_place_modified.append(
                                ReconcileModifiedItem(
                                    task_id=ex.task_id,
                                    drawing_number=ex.drawing_number,
                                    filename=Path(ap).name,
                                    old_md5=old_md5,
                                    new_md5=new_md5,
                                    match_reason="已加载文件原地修改",
                                )
                            )
                        else:
                            ex.file_md5 = new_md5
                continue

            group = norm_groups.get(key, "")
            if not group and source_groups and p in source_groups:
                group = source_groups[p]
            new_items.append((ap, group))

        scanned_list = list(scanned_dirs or ())
        if not new_items:
            if scanned_list or in_place_modified:
                self._reconcile_and_commit_imported_tasks(
                    [],
                    scanned_dirs=scanned_list,
                    already_in_tasks=True,
                    extra_modified=in_place_modified,
                )
            return

        has_non_raster = any(Path(ap).suffix.lower() not in RASTER_EXTS for ap, _grp in new_items)
        is_pkg_archiving = (
            self._active_package is not None
            and self._archive_worker is not None
            and self._archive_worker.isRunning()
        )
        if has_non_raster or is_pkg_archiving:
            self._pending_import_batches.append(new_items)
            self._pending_import_scanned_dirs.append(scanned_list)
            self._pending_import_extra_modified.append(in_place_modified)
            self._start_next_import_batch()
            self._refresh_stop_button_state()
            return

        batch_tasks: List[TaskRecord] = []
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
            file_md5 = ""
            file_size = 0
            file_mtime_ns = 0
            try:
                file_md5, file_size, file_mtime_ns = compute_file_md5(ap)
            except OSError:
                pass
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
                file_md5=file_md5,
                file_size=file_size,
                file_mtime_ns=file_mtime_ns,
            )
            batch_tasks.append(task)
            existing_by_source[os.path.normcase(ap)] = task

        if batch_tasks or scanned_list or in_place_modified:
            self._reconcile_and_commit_imported_tasks(
                batch_tasks,
                scanned_dirs=scanned_list,
                already_in_tasks=False,
                extra_modified=in_place_modified,
            )
        if batch_tasks:
            self.log(f"已导入 {len(batch_tasks)} 份图纸/CAD文件（失败 {failed}，当前共 {len(self.tasks)} 项）。")

    def _start_next_import_batch(self) -> None:
        if self._import_worker is not None and self._import_worker.isRunning():
            return
        if self._archive_worker is not None and self._archive_worker.isRunning():
            return
        if not self._pending_import_batches:
            return
        items = self._pending_import_batches.pop(0)
        scanned = self._pending_import_scanned_dirs.pop(0) if self._pending_import_scanned_dirs else []
        extra_mod = self._pending_import_extra_modified.pop(0) if self._pending_import_extra_modified else []
        self._current_import_tasks = []
        self._current_import_scanned_dirs = list(scanned)
        self._current_import_extra_modified = list(extra_mod)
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
        if self.cfg.output_layout_mode == "sidecar" and self._active_package is None:
            try:
                hydrate_task_from_sidecar(task)
            except Exception as exc:
                logger.debug("Sidecar hydrate on import skipped for %s: %s", src, exc)
        self._apply_filename_non_part_rule(task)
        self.tasks.append(task)
        self.task_map[task.task_id] = task
        self._user_cleared_all_tasks = False
        self._current_import_tasks.append(task)
        self._import_dirty_count += 1
        if task.source_kind != "image":
            self.log(f"[导入完成] {Path(src).name if src else task.drawing_number} [{task.source_kind.upper()}]")
        if self._import_dirty_count >= 25:
            self._import_dirty_count = 0
            self._rebuild_table(refresh_fs=False)

    def _on_import_item_failed(self, name: str, err: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self.log(f"[导入失败] {name}: {err}")

    def _start_package_archive_worker(
        self,
        batch_tasks: List[TaskRecord],
        *,
        scanned_dirs: Optional[Sequence[str]],
        extra_modified: Optional[List[ReconcileModifiedItem]],
        already_in_tasks: bool = True,
    ) -> None:
        if self._active_package is None:
            return
        auto_guessed_ids: Set[str] = {
            t.task_id for t in batch_tasks if t.task_id in self._auto_filename_skipped_ids
        }
        gen = self._package_scope_generation
        worker = PackageReconcileArchiveWorker(
            generation=gen,
            active_package=self._active_package,
            batch_tasks=batch_tasks,
            existing_tasks=self.tasks,
            scanned_dirs=scanned_dirs,
            extra_modified=extra_modified,
            last_bom_path=self._last_bom_path,
            auto_guessed_ids=auto_guessed_ids,
            already_in_tasks=already_in_tasks,
            parent=self,
        )
        worker.progress.connect(self._on_package_archive_progress)
        worker.archive_finished.connect(self._on_package_archive_finished)
        worker.archive_failed.connect(self._on_package_archive_failed)
        self._archive_worker = worker
        self._set_job_running(
            "archive",
            "__archive__",
            f"归档原图与MD5比对 0/{len(batch_tasks)}...",
            reset_start=True,
        )
        self.log(f"[项目包归档] 后台开始归档原图与 MD5 比对（共 {len(batch_tasks)} 项）...")
        worker.start()

    def _on_package_archive_progress(self, done: int, total: int, label: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        worker = self._archive_worker
        if (
            worker is None
            or (self.sender() is not None and self.sender() is not worker)
            or worker.is_cancelled()
        ):
            return
        self._set_job_running(
            "archive",
            "__archive__",
            f"归档原图与MD5比对 {done}/{total} · {label}",
            reset_start=False,
        )

    def _finalize_active_archive_worker(self, worker: Optional[PackageReconcileArchiveWorker]) -> None:
        self._archive_worker = None
        if worker is not None:
            for sig_name in ("progress", "archive_finished", "archive_failed"):
                sig = getattr(worker, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):
                        pass
            if worker.wait(2000):
                worker.deleteLater()
            else:
                _retire_qthread(worker)
        self._clear_job_running("archive", "__archive__")

    def _on_package_archive_failed(self, generation: int, err: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        worker = self._archive_worker
        if (
            generation != self._package_scope_generation
            or (self.sender() is not None and self.sender() is not worker)
        ):
            return
        self._finalize_active_archive_worker(worker)
        self.log(f"[项目包归档失败] {err}")
        self._rebuild_table()
        if not self._closing and self._pending_import_batches:
            self._start_next_import_batch()
        self._refresh_stop_button_state()

    def _on_package_archive_finished(self, generation: int, result: object) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        worker = self._archive_worker
        if (
            generation != self._package_scope_generation
            or (self.sender() is not None and self.sender() is not worker)
        ):
            return
        self._finalize_active_archive_worker(worker)
        if self._active_package is None or not isinstance(result, PackageReconcileResult):
            return

        self._commit_archived_package_batch(result)
        if not self._closing and self._pending_import_batches:
            self._start_next_import_batch()
        self._refresh_stop_button_state()

    def _commit_archived_package_batch(self, res: PackageReconcileResult) -> None:
        """Apply completed background MD5 reconciliation + package archiving deltas without clobbering concurrent edits."""
        if self._active_package is None:
            return
        for fname, err in res.copy_errors:
            self.log(f"[项目包复制源图失败] {fname}: {err}")

        report = res.report
        self._last_reconciliation_report = report

        _ARCHIVE_STORAGE_FIELDS: Tuple[str, ...] = (
            "source_path",
            "image_path",
            "dxf_path",
            "file_md5",
            "file_size",
            "file_mtime_ns",
        )
        _RECONCILE_AI_FIELDS: Tuple[str, ...] = (
            "spec_json",
            "custom_script",
            "rotation_deg",
            "md5_state",
            "previous_md5",
            "previous_spec_json",
            "previous_custom_script",
            "analyze_status",
            "calculated_mass_kg",
            "mass_diff_pct",
        )
        _RECONCILE_META_FIELDS: Tuple[str, ...] = (
            "drawing_number",
            "part_name",
            "material",
            "bom_qty",
            "bom_weight_kg",
            "custom_group",
        )

        live_batch: List[TaskRecord] = []
        diverged_ai_ids: Set[str] = set()
        user_overrode_non_part_ids: Set[str] = set()
        for archived_t in res.batch_tasks:
            live_t = self.task_map.get(archived_t.task_id)
            if live_t is None:
                if res.already_in_tasks:
                    continue
                self.tasks.append(archived_t)
                self.task_map[archived_t.task_id] = archived_t
                self._user_cleared_all_tasks = False
                live_t = archived_t
            else:
                init_t = res.initial_by_id.get(archived_t.task_id)
                for fld in _ARCHIVE_STORAGE_FIELDS:
                    new_val = getattr(archived_t, fld)
                    if init_t is None or new_val != getattr(init_t, fld):
                        setattr(live_t, fld, new_val)

                live_ai_diverged = (
                    self._is_task_active(live_t)
                    or (
                        init_t is not None
                        and live_t.spec_json != init_t.spec_json
                        and bool((live_t.spec_json or "").strip())
                    )
                    or (
                        init_t is not None
                        and live_t.analyze_status != init_t.analyze_status
                        and (
                            any(tok in (live_t.analyze_status or "") for tok in ACTIVE_STATUS_TOKENS)
                            or is_task_analyzed_complete(live_t)
                        )
                    )
                )
                if live_ai_diverged:
                    diverged_ai_ids.add(live_t.task_id)
                else:
                    for fld in _RECONCILE_AI_FIELDS:
                        new_val = getattr(archived_t, fld)
                        if init_t is None or (
                            new_val != getattr(init_t, fld)
                            and getattr(live_t, fld) == getattr(init_t, fld)
                        ):
                            setattr(live_t, fld, new_val)
                    if init_t is None or (
                        archived_t.notes != init_t.notes and live_t.notes == init_t.notes
                    ):
                        live_t.notes = archived_t.notes

                for fld in _RECONCILE_META_FIELDS:
                    new_val = getattr(archived_t, fld)
                    if init_t is None or (
                        new_val != getattr(init_t, fld)
                        and getattr(live_t, fld) == getattr(init_t, fld)
                    ):
                        setattr(live_t, fld, new_val)

                if init_t is None:
                    live_t.tags = list(archived_t.tags)
                elif archived_t.tags != init_t.tags:
                    if live_t.tags == init_t.tags:
                        live_t.tags = list(archived_t.tags)
                    else:
                        live_t.tags = normalize_task_tags(list(live_t.tags) + list(archived_t.tags))

                if init_t is not None and live_t.manual_non_part != init_t.manual_non_part:
                    user_overrode_non_part_ids.add(live_t.task_id)
                else:
                    live_t.manual_non_part = archived_t.manual_non_part
            live_batch.append(live_t)

        auto_skipped_cnt = 0
        for t in live_batch:
            was_auto_guessed = t.task_id in res.auto_guessed_ids
            self._auto_filename_skipped_ids.discard(t.task_id)
            if t.task_id in user_overrode_non_part_ids or t.task_id in diverged_ai_ids or self._is_task_active(t):
                continue
            has_cached_part_spec = bool((t.spec_json or "").strip()) and not is_non_part_spec(t.get_spec())
            if was_auto_guessed and has_cached_part_spec and not t.manual_non_part:
                if t.sw_status == SW_STATUS_SKIPPED:
                    t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
                if t.qa_status == SW_STATUS_SKIPPED:
                    t.qa_status = "未质检"
                self._default_unchecked_task_ids.discard(t.task_id)
                existing_row = self._find_task_row(t.task_id)
                if existing_row >= 0:
                    chk_item = self.tbl.item(existing_row, 0)
                    if chk_item is not None and chk_item.checkState() == Qt.CheckState.Unchecked:
                        prev_pop = self._populating_table
                        prev_blk = self.tbl.blockSignals(True)
                        self._populating_table = True
                        try:
                            chk_item.setCheckState(Qt.CheckState.Checked)
                        finally:
                            self.tbl.blockSignals(prev_blk)
                            self._populating_table = prev_pop
            elif t.manual_non_part:
                if not has_completed_sw_artifacts(t):
                    if not (t.spec_json or "").strip() and "跳过" not in (t.analyze_status or ""):
                        t.analyze_status = "已跳过(非零件图)"
                    t.sw_status = SW_STATUS_SKIPPED
                    t.qa_status = SW_STATUS_SKIPPED
                self._default_unchecked_task_ids.add(t.task_id)
            elif self._apply_filename_non_part_rule(t):
                self._auto_filename_skipped_ids.discard(t.task_id)
                auto_skipped_cnt += 1
        if auto_skipped_cnt:
            self.log(f"[非零件图预筛] 已按文件名自动标记跳过 {auto_skipped_cnt} 份非零件图（右键可恢复按零件处理）。")

        batch_ids = {t.task_id for t in live_batch}
        pre_existing = [t for t in self.tasks if t.task_id not in batch_ids]
        drop_dup_ids: Set[str] = set()
        for t in live_batch:
            if self._is_task_active(t) or t.task_id in diverged_ai_ids:
                continue
            orig_name_low = res.orig_name_low_by_id.get(t.task_id, "")
            norm_dno = normalize_drawing_no(t.drawing_number)
            if t.md5_state != "modified":
                norm_src = os.path.normcase(os.path.abspath(t.source_path)) if t.source_path else ""
                dup = next(
                    (
                        ex
                        for ex in pre_existing
                        if (t.file_md5 and ex.file_md5 == t.file_md5 and ex.source_group == t.source_group)
                        or (
                            norm_src
                            and ex.source_path
                            and os.path.normcase(os.path.abspath(ex.source_path)) == norm_src
                        )
                    ),
                    None,
                )
                if dup is not None:
                    if not (dup.spec_json or "").strip() and (t.spec_json or "").strip():
                        dup.spec_json = t.spec_json
                        if t.custom_script:
                            dup.custom_script = t.custom_script
                        dup.rotation_deg = t.rotation_deg
                        dup.analyze_status = t.analyze_status
                        dup.md5_state = t.md5_state
                        dup.notes = t.notes
                        if not dup.part_name and t.part_name:
                            dup.part_name = t.part_name
                        if not dup.material and t.material:
                            dup.material = t.material
                    drop_dup_ids.add(t.task_id)
                    continue
            elif t.md5_state == "modified" and t.previous_md5:
                existing_target = next(
                    (
                        ex
                        for ex in pre_existing
                        if ex.file_md5 == t.previous_md5
                        and (
                            (orig_name_low and Path(ex.source_path or ex.image_path).name.lower() == orig_name_low)
                            or (norm_dno and normalize_drawing_no(ex.drawing_number) == norm_dno)
                        )
                    ),
                    None,
                )
                if existing_target is not None:
                    existing_target.source_path = t.source_path
                    existing_target.image_path = t.image_path
                    existing_target.dxf_path = t.dxf_path
                    existing_target.file_md5 = t.file_md5
                    existing_target.file_size = t.file_size
                    existing_target.file_mtime_ns = t.file_mtime_ns
                    existing_target.md5_state = "modified"
                    existing_target.previous_md5 = t.previous_md5
                    existing_target.previous_spec_json = t.previous_spec_json
                    existing_target.previous_custom_script = t.previous_custom_script
                    existing_target.analyze_status = t.analyze_status
                    existing_target.notes = t.notes
                    drop_dup_ids.add(t.task_id)

        if drop_dup_ids:
            self.tasks = [x for x in self.tasks if x.task_id not in drop_dup_ids]
            for did in drop_dup_ids:
                self.task_map.pop(did, None)

        cancel_note = "（已中断）" if res.cancelled else ""
        self.log(
            f"[项目包归档] 已将 {res.copied_count} 份原图复制归档至 "
            f"{self._active_package.root.name}\\00_原始图纸_Sources\\{cancel_note}（当前包内共 {len(self.tasks)} 项图纸）。"
        )

        self._rebuild_table()
        self._schedule_save_state()

        if report.has_findings():
            self.log(f"[MD5比对] {report.summary_line()}")
        if report.missing_files:
            for m in report.missing_files:
                self.log(f"[缺失图纸] {m.filename} (图号={m.drawing_number or '-'}, 原目录={m.folder})")
            self._notify_missing_drawings(report)

        dup_report = self._refresh_duplicate_report()
        surviving_batch_ids = {t.task_id for t in live_batch if t.task_id in self.task_map}
        if surviving_batch_ids and (surviving_batch_ids & dup_report.all_involved_task_ids):
            self.log(
                f"[图纸查重] {dup_report.summary_line()}，"
                "可在左侧【疑似重复图纸】或【工具 -> 图纸查重与去重】中一键复用规格或去重以节省费用与建模时间。"
            )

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
        batch_tasks = list(self._current_import_tasks)
        batch_scanned = list(self._current_import_scanned_dirs)
        batch_extra_mod = list(self._current_import_extra_modified)
        self._current_import_tasks.clear()
        self._current_import_scanned_dirs.clear()
        self._current_import_extra_modified.clear()

        status_note = "（已取消）" if cancelled else ""
        self.log(f"后台导入结束{status_note}：新增 {added} 份，失败 {failed} 份（当前共 {len(self.tasks)} 项）。")

        if self._active_package is not None and len(batch_tasks) > 5:
            self._rebuild_table(refresh_fs=False)
            self._start_package_archive_worker(
                batch_tasks,
                scanned_dirs=None if cancelled else batch_scanned,
                extra_modified=batch_extra_mod,
                already_in_tasks=True,
            )
            self._refresh_stop_button_state()
            return

        if not cancelled and (batch_tasks or batch_scanned or batch_extra_mod):
            self._reconcile_and_commit_imported_tasks(
                batch_tasks,
                scanned_dirs=batch_scanned,
                already_in_tasks=True,
                extra_modified=batch_extra_mod,
            )
        elif cancelled and (batch_tasks or batch_extra_mod):
            self._reconcile_and_commit_imported_tasks(
                batch_tasks,
                scanned_dirs=None,
                already_in_tasks=True,
                extra_modified=batch_extra_mod,
            )
        else:
            self._rebuild_table()
            self._save_state()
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
            or (self._archive_worker is not None and self._archive_worker.isRunning())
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
            self._qa_repair_pending_build.discard(tid)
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
        if self._active_package is not None:
            dest_hint = (
                f"当前处于【项目包模式：{self._active_package.root.name}】—"
                " 所选图纸将自动复制归档至包内 00_原始图纸_Sources\\，原目录文件保持不变。"
            )
        else:
            dest_hint = (
                "当前处于【临时/目录模式】—"
                " 原始图纸将保留在原目录不复制，仅写入轻量化 .bp2sw_folder.json 缓存。"
            )
        dlg = MultiFolderImportDialog(
            initial_folders=initial_folders,
            last_dir=self.cfg.last_import_dir,
            parent=self,
            palette=self._theme_palette,
            existing_task_keys=[_task_source_key(t) for t in self.tasks],
            import_destination_hint=dest_hint,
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
                self._save_cfg()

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
                scanned_dirs = list(dict.fromkeys([f.dir_path for f in selected] + list(roots)))
                self._add_image_paths(paths, source_groups=groups, scanned_dirs=scanned_dirs)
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
            self._save_cfg()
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
        if len(dirs) == 1 and not media and not boms and is_project_package_dir(Path(dirs[0])):
            if self._has_active_or_queued_jobs():
                QMessageBox.warning(self, "任务运行中", "请先等待或停止当前后台任务后再打开其他项目包。")
                event.acceptProposedAction()
                return
            try:
                self.open_project_package(dirs[0])
            except (ProjectStoreError, OSError) as exc:
                QMessageBox.warning(self, "打开项目包失败", str(exc))
            event.acceptProposedAction()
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
        scanned_dirs: List[str] = [os.path.abspath(folder)]

        def _collect_dirs(node) -> None:
            scanned_dirs.append(os.path.abspath(node.path))
            for ch in node.children:
                _collect_dirs(ch)

        for root_node in scan.roots:
            _collect_dirs(root_node)
            for sf in root_node.iter_files():
                found.append(sf.path)
                source_groups[os.path.normcase(os.path.abspath(sf.path))] = sf.source_group
        for cur_dir, dirnames, filenames in os.walk(folder):
            dirnames[:] = [d for d in dirnames if not is_ignored_dir_name(d)]
            if any(fn.lower() == ".bp2sw_folder.json" for fn in filenames):
                scanned_dirs.append(os.path.abspath(cur_dir))
        scanned_dirs = list(dict.fromkeys(scanned_dirs))

        if replace_outside:
            ok, _removed = self._prune_tasks_outside(set(source_groups.keys()))
            if not ok:
                return

        self.cfg.last_import_dir = folder
        self._save_cfg()

        auto_bom = scan.bom_candidates[0] if scan.bom_candidates else None
        if auto_bom and (replace_outside or not self.bom_data):
            try:
                self.bom_data = load_bom_excel(auto_bom)
                self._last_bom_path = os.path.abspath(auto_bom)
                if self._active_package is not None:
                    dst_bom, _bmd5, _bsz = self._active_package.import_bom_file(auto_bom)
                    self._last_bom_path = str(dst_bom)
                self.log(f"已自动识别并加载 BOM 表: {os.path.basename(auto_bom)} ({len(self.bom_data)} 项)")
            except Exception as e:
                self.log(f"自动解析 BOM 失败: {e}")

        self._add_image_paths(found, source_groups=source_groups, scanned_dirs=scanned_dirs)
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
            self._last_bom_path = os.path.abspath(xlsx)
            pkg_bom_note = ""
            if self._active_package is not None:
                dst_bom, _bmd5, _bsz = self._active_package.import_bom_file(xlsx)
                self._last_bom_path = str(dst_bom)
                pkg_bom_note = f"（已复制到项目包 00_BOM/{dst_bom.name}）"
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
            self.log(f"BOM 导入成功：{len(self.bom_data)} 条记录，已匹配当前列表 {matched} 项。{pkg_bom_note}")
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
                self._user_cleared_all_tasks = False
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
    def _rebuild_table(self, *, refresh_fs: bool = True):
        self._invalidate_path_exists_cache()
        if hasattr(self, "_deferred_ui_refresh_timer") and self._deferred_ui_refresh_timer.isActive():
            self._deferred_ui_refresh_timer.stop()
        self._deferred_ui_refresh_fs = False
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
            self._task_row_index = {t.task_id: r for r, t in enumerate(self.tasks)}
            self.tbl.setRowCount(len(self.tasks))
            for row, t in enumerate(self.tasks):
                if t.task_id in checked_by_id:
                    chk_state = checked_by_id[t.task_id]
                elif t.task_id in self._default_unchecked_task_ids:
                    self._default_unchecked_task_ids.discard(t.task_id)
                    chk_state = Qt.CheckState.Unchecked
                else:
                    chk_state = Qt.CheckState.Checked
                self._populate_row(row, t, keep_checked=True, chk_state=chk_state)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_group_filter_items()
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=refresh_fs)
        self._apply_table_filter(refresh_counts=False)
        self._update_stats()
        self._refresh_stop_button_state()
        self._refresh_quote_sync_bar()
        restored = False
        if prev_tid:
            r = self._find_task_row(prev_tid)
            if r >= 0:
                prev_blk = self.tbl.blockSignals(True)
                try:
                    self.tbl.setCurrentCell(r, 1)
                    self.tbl.selectRow(r)
                finally:
                    self.tbl.blockSignals(prev_blk)
                self.current_task_id = prev_tid
                if prev_tid in self.task_map:
                    self._show_task_details(self.task_map[prev_tid])
                restored = True
        if not restored:
            self.current_task_id = None
            self._clear_task_details()

    def _reset_table_sort_state(self) -> None:
        """Clear table sort column/order and header sort indicator on project switch or reload."""
        self._sort_column = None
        self._sort_order = Qt.SortOrder.AscendingOrder
        if hasattr(self, "tbl"):
            hdr = self.tbl.horizontalHeader()
            hdr.setSortIndicatorShown(False)
            hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)

    def _on_table_header_clicked(self, col: int) -> None:
        """Sort `self.tasks` in-place when clicking sortable column headers (1=图号, 6=质量评分, 7=重量偏差)."""
        if col not in (1, 6, 7):
            return
        if self._sort_column == col:
            order = (
                Qt.SortOrder.DescendingOrder
                if self._sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
        else:
            order = Qt.SortOrder.AscendingOrder
        self._sort_column = col
        self._sort_order = order

        reverse = order == Qt.SortOrder.DescendingOrder
        if col == 1:
            keyed = [((t.drawing_number or "").strip(), idx, t) for idx, t in enumerate(self.tasks)]
            valid = [x for x in keyed if x[0]]
            unscored = [x for x in keyed if not x[0]]
            valid.sort(key=lambda x: (x[0].lower(), x[1] if not reverse else -x[1]), reverse=reverse)
            self.tasks = [x[2] for x in valid] + [x[2] for x in unscored]
        elif col == 6:
            scored = [(compute_task_quality_score(t).sort_key, idx, t) for idx, t in enumerate(self.tasks)]
            valid = [x for x in scored if x[0] >= 0]
            unscored = [x for x in scored if x[0] < 0]
            valid.sort(key=lambda x: (x[0], x[1] if not reverse else -x[1]), reverse=reverse)
            self.tasks = [x[2] for x in valid] + [x[2] for x in unscored]
        elif col == 7:
            measured = [
                (
                    abs(float(t.mass_diff_pct))
                    if (t.mass_diff_pct is not None and math.isfinite(t.mass_diff_pct))
                    else None,
                    idx,
                    t,
                )
                for idx, t in enumerate(self.tasks)
            ]
            valid = [x for x in measured if x[0] is not None]
            unscored = [x for x in measured if x[0] is None]
            valid.sort(key=lambda x: (x[0], x[1] if not reverse else -x[1]), reverse=reverse)
            self.tasks = [x[2] for x in valid] + [x[2] for x in unscored]

        hdr = self.tbl.horizontalHeader()
        hdr.setSortIndicatorShown(True)
        hdr.setSortIndicator(col, order)
        self._rebuild_table(refresh_fs=False)

    def _on_table_cell_double_clicked(self, row: int, col: int) -> None:
        if col not in (5, 6):
            return
        if row < 0 or row >= len(self.tasks) or self.tbl.isRowHidden(row):
            return
        t = self.tasks[row]
        self.current_task_id = t.task_id
        self._open_qa_detail_dialog(t)

    def _style_for_quality_tier(self, tier: str) -> Optional[Tuple[QColor, QColor]]:
        p = self._theme_palette
        if tier == "ok":
            return QColor(p.badge_ok_bg), QColor(p.badge_ok_fg)
        if tier == "info":
            return QColor(p.badge_run_bg), QColor(p.badge_run_fg)
        if tier == "warn":
            return QColor(p.badge_warn_bg), QColor(p.badge_warn_fg)
        if tier == "err":
            return QColor(p.badge_err_bg), QColor(p.badge_err_fg)
        return None

    def _style_for_status(self, text: str) -> Optional[Tuple[QColor, QColor]]:
        p = self._theme_palette
        if any(k in text for k in ("失败", "错误", "未通过")):
            return QColor(p.badge_err_bg), QColor(p.badge_err_fg)
        if any(k in text for k in ("待返工", "返工", "待复检")):
            return QColor(p.badge_warn_bg), QColor(p.badge_warn_fg)
        if "跳过" in text:
            return QColor(p.badge_skip_bg), QColor(p.badge_skip_fg)
        if any(k in text for k in ("完成", "通过", "已核对", "已缓存")):
            return QColor(p.badge_ok_bg), QColor(p.badge_ok_fg)
        if any(k in text for k in ("中", "排队", "执行", "等待AGY", "自愈纠错")):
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
            eff_group = t.effective_group()
            grp_tag_parts: List[str] = []
            if eff_group:
                grp_tag_parts.append(f"[{eff_group}]")
            if t.tags:
                grp_tag_parts.extend(f"#{tag}" for tag in t.tags)
            grp_tag_str = " ".join(grp_tag_parts)

            tip_lines: List[str] = []
            if eff_group:
                if t.custom_group:
                    tip_lines.append(f"自定义分组: {t.custom_group}")
                if t.source_group and t.source_group != t.custom_group:
                    tip_lines.append(f"来源分组: {t.source_group}")
            if t.tags:
                tip_lines.append(f"文档标记: {', '.join(t.tags)}")
            if t.manual_non_part:
                tip_lines.append("分类: 人工/规则标记为非零件图（跳过建模）")
            if t.source_path:
                tip_lines.append(f"源文件: {t.source_path}")
            if self._is_task_archived_in_package(t):
                tip_lines.append("存储: 项目包内已归档")
            else:
                tip_lines.append("存储: 外部原目录（临时模式）")
            row_tip = "\n".join(tip_lines)
            qres = compute_task_quality_score(t)
            qa_disp = str(t.qa_status or "")
            rw_fail_cnt = int(t.rework_fail_count or 0)
            if rw_fail_cnt > 0 and is_qa_failed(t.qa_status):
                qa_disp = f"{qa_disp} ×{rw_fail_cnt}"
            vals = [
                t.drawing_number,
                t.part_name or (Path(t.image_path).stem if t.image_path else "-"),
                t.analyze_status,
                t.sw_status,
                qa_disp,
                qres.short_label,
                diff_str,
                grp_tag_str,
            ]
            for c_off, val in enumerate(vals, start=1):
                it = QTableWidgetItem(str(val))
                if c_off in (1, 2, 8) and row_tip:
                    it.setToolTip(row_tip)
                if c_off in (3, 4, 5):
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if c_off == 5 and rw_fail_cnt > 0:
                        it.setToolTip(f"累计返工仍未通过：{rw_fail_cnt} 次")
                    style = self._style_for_status(str(val))
                    if style is not None:
                        bg, fg = style
                        it.setBackground(QBrush(bg))
                        it.setForeground(QBrush(fg))
                elif c_off == 6:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if qres.tooltip:
                        it.setToolTip(qres.tooltip)
                    q_style = self._style_for_quality_tier(qres.tier)
                    if q_style is not None:
                        bg, fg = q_style
                        it.setBackground(QBrush(bg))
                        it.setForeground(QBrush(fg))
                elif c_off == 7:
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

    def _get_spec_cache_entry(self, task: TaskRecord) -> Tuple[bool, bool]:
        """Return cached (is_valid_spec, is_non_part_spec) for task.spec_json."""
        raw = task.spec_json or ""
        if not raw.strip():
            self._spec_valid_cache.pop(task.task_id, None)
            return False, False
        cached = self._spec_valid_cache.get(task.task_id)
        if cached is not None and len(cached[0]) == len(raw) and cached[0] == raw:
            return cached[1], cached[2]
        spec = task.get_spec()
        is_valid = spec is not None
        is_np = is_non_part_spec(spec)
        self._spec_valid_cache[task.task_id] = (raw, is_valid, is_np)
        return is_valid, is_np

    def _has_valid_spec(self, task: TaskRecord) -> bool:
        return self._get_spec_cache_entry(task)[0]

    def _is_task_non_part_cached(self, task: TaskRecord) -> bool:
        if task.manual_non_part or "跳过" in (task.sw_status or ""):
            return True
        return self._get_spec_cache_entry(task)[1]

    def _path_exists_cached(self, path: str, ttl_s: float = 5.0) -> bool:
        p = (path or "").strip()
        if not p:
            return False
        now = time.monotonic()
        entry = self._path_exists_cache.get(p)
        if entry is not None and (now - entry[1]) < ttl_s:
            return entry[0]
        exists = os.path.exists(p)
        if len(self._path_exists_cache) > 4096:
            self._path_exists_cache.clear()
        self._path_exists_cache[p] = (exists, now)
        return exists

    def _invalidate_path_exists_cache(self, *paths: str) -> None:
        if not paths:
            self._path_exists_cache.clear()
            return
        for p in paths:
            if p:
                self._path_exists_cache.pop(p.strip(), None)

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

        n_ai = sum(
            1
            for t in checked
            if t.image_path and self._path_exists_cached(t.image_path) and not self._is_task_non_part_cached(t)
        )
        n_sw = sum(1 for t in checked if self._has_valid_spec(t) and not self._is_task_non_part_cached(t))
        n_redrw = sum(
            1
            for t in checked
            if self._has_valid_spec(t)
            and not self._is_task_non_part_cached(t)
            and bool(t.part_path)
            and self._path_exists_cached(t.part_path)
        )
        n_qa = sum(
            1
            for t in checked
            if t.preview_drw_path and self._path_exists_cached(t.preview_drw_path)
            and t.image_path and self._path_exists_cached(t.image_path)
            and not self._is_task_non_part_cached(t)
        )
        self.lbl_sel_count.setText(f"已选 {len(checked)}/{visible_count}")
        self.btn_analyze_batch.setText(f"1. 识图 ({n_ai})")
        self.btn_sw_batch.setText(f"2. SW建模出图 ({n_sw})")
        self.btn_redrw_batch.setText(f"重出图 ({n_redrw})")
        self.btn_qa_batch.setText(f"3. 视觉质检 ({n_qa})")
        self._refresh_active_filter_button()

    def _is_task_active_or_running(self, t: TaskRecord) -> bool:
        if any(tid == t.task_id for kind, tid in self._running_jobs if kind not in ("import", "archive")):
            return True
        return any(
            tok in (s or "")
            for s in (t.analyze_status, t.sw_status, t.qa_status)
            for tok in ACTIVE_STATUS_TOKENS
        )

    def _should_hide_task_row(
        self,
        t: TaskRecord,
        *,
        query: str,
        selected_group: str,
    ) -> bool:
        if (
            hasattr(self, "btn_filter_active")
            and shiboken6.isValid(self.btn_filter_active)
            and self.btn_filter_active.isChecked()
            and not self._is_task_active_or_running(t)
        ):
            return True
        eff_grp = t.effective_group()
        if selected_group and eff_grp != selected_group:
            return True
        if query:
            tags_str = " ".join(t.tags)
            hay = f"{t.drawing_number} {t.part_name} {t.material} {t.source_group} {t.custom_group} {tags_str} {t.image_path}".lower()
            if query not in hay:
                return True
        return not self._task_matches_panel_filter(t)

    def _refresh_task_row(self, tid: str, *, refresh_fs: bool = False, persist: bool = True):
        r = self._find_task_row(tid)
        if r >= 0:
            t = self.tasks[r]
            self._invalidate_path_exists_cache(
                t.image_path,
                t.preview_3d_path,
                t.preview_drw_path,
                t.part_path,
                t.step_path,
                t.drawing_path,
                t.pdf_path,
                t.dwg_path,
            )
            self._populate_row(r, t, keep_checked=True)
            if self._panel_filter_kind == "status" and self._panel_filter_value == "duplicate":
                self._refresh_duplicate_report()
            q = self.ed_search.text().strip().lower()
            selected_group = ""
            if hasattr(self, "cb_group_filter") and self.cb_group_filter.count() > 0:
                selected_group = str(self.cb_group_filter.currentData() or "")
            hide = self._should_hide_task_row(t, query=q, selected_group=selected_group)
            if hide != self.tbl.isRowHidden(r):
                self.tbl.setRowHidden(r, hide)
        if self.current_task_id == tid and tid in self.task_map:
            self._show_task_details(self.task_map[tid])
        self._update_stats()
        self._refresh_stop_button_state()
        self._refresh_quote_sync_bar()
        self._schedule_deferred_ui_refresh(refresh_fs=refresh_fs)
        if persist:
            self._schedule_save_state()

    def _refresh_group_filter_items(self):
        if not hasattr(self, "cb_group_filter"):
            return
        counts: Dict[str, int] = {}
        for t in self.tasks:
            grp = t.effective_group()
            if grp:
                counts[grp] = counts.get(grp, 0) + 1
        prev_group = str(self.cb_group_filter.currentData() or "")
        self.cb_group_filter.blockSignals(True)
        try:
            self.cb_group_filter.clear()
            if not counts:
                self.group_filter_bar.setVisible(False)
                if hasattr(self, "_group_row_spacer"):
                    self._group_row_spacer.setVisible(True)
                return
            self.group_filter_bar.setVisible(True)
            if hasattr(self, "_group_row_spacer"):
                self._group_row_spacer.setVisible(False)
            self.cb_group_filter.addItem(f"全部分组 ({len(self.tasks)})", "")
            restore_idx = 0
            for idx, grp in enumerate(sorted(counts.keys()), start=1):
                self.cb_group_filter.addItem(f"{grp} ({counts[grp]})", grp)
                if grp == prev_group:
                    restore_idx = idx
            self.cb_group_filter.setCurrentIndex(restore_idx)
        finally:
            self.cb_group_filter.blockSignals(False)

    def _apply_table_filter(self, *, refresh_counts: bool = True):
        q = self.ed_search.text().strip().lower()
        selected_group = ""
        if hasattr(self, "cb_group_filter") and self.cb_group_filter.count() > 0:
            selected_group = str(self.cb_group_filter.currentData() or "")
        for r, t in enumerate(self.tasks):
            hide = self._should_hide_task_row(t, query=q, selected_group=selected_group)
            if hide != self.tbl.isRowHidden(r):
                self.tbl.setRowHidden(r, hide)
        if refresh_counts:
            self._refresh_selection_and_pipeline_counts()

    def _batch_check(self, mode: str):
        norm_mode = "qa_failed" if mode == "failed_qa" else mode
        highlighted_rows = set(self._get_selected_visible_rows()) if norm_mode == "highlighted" else set()
        dup_ids: Set[str] = (
            self._refresh_duplicate_report().duplicate_task_ids
            if norm_mode == "duplicates"
            else set()
        )
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            for r, t in enumerate(self.tasks):
                if self.tbl.isRowHidden(r):
                    continue
                it = self.tbl.item(r, 0)
                if not it:
                    continue
                if norm_mode == "all":
                    should_check = True
                elif norm_mode == "none":
                    should_check = False
                elif norm_mode == "invert":
                    should_check = it.checkState() != Qt.CheckState.Checked
                elif norm_mode == "todo":
                    should_check = ("完成" not in t.sw_status) and ("跳过" not in t.sw_status) and (not is_task_non_part(t))
                elif norm_mode == "highlighted":
                    should_check = r in highlighted_rows
                elif norm_mode == "duplicates":
                    should_check = t.task_id in dup_ids
                elif norm_mode == "ai_todo":
                    should_check = (not is_task_analyzed_complete(t)) and (not is_task_non_part(t))
                elif norm_mode == "ai_done":
                    should_check = is_task_analyzed_complete(t) and (not is_task_non_part(t))
                elif norm_mode == "ai_review":
                    should_check = (
                        ("待复核" in t.analyze_status)
                        or ("MD5变化" in t.analyze_status)
                        or (t.md5_state == "modified")
                    )
                elif norm_mode == "ai_failed":
                    should_check = "失败" in t.analyze_status
                elif norm_mode == "non_part":
                    should_check = is_task_non_part(t)
                elif norm_mode == "sw_todo":
                    should_check = (
                        self._has_valid_spec(t)
                        and (not is_task_non_part(t))
                        and (not is_task_sw_complete(t))
                    )
                elif norm_mode == "sw_done":
                    should_check = is_task_sw_complete(t)
                elif norm_mode == "sw_failed":
                    should_check = "失败" in t.sw_status
                elif norm_mode == "qa_todo":
                    should_check = (
                        is_task_sw_complete(t)
                        and (not is_task_non_part(t))
                        and (not is_qa_passed(t.qa_status))
                        and (not is_qa_failed(t.qa_status))
                    )
                elif norm_mode == "qa_not_passed":
                    should_check = (
                        (not is_qa_passed(t.qa_status))
                        and (not is_task_non_part(t))
                        and ("跳过" not in (t.sw_status or ""))
                    )
                elif norm_mode == "qa_passed":
                    should_check = is_qa_passed(t.qa_status)
                elif norm_mode == "qa_failed":
                    should_check = is_qa_failed(t.qa_status)
                elif norm_mode == "qa_3d_severe":
                    should_check = (
                        t.qa_3d_score is not None
                        and t.qa_3d_score < 70
                        and (not is_task_non_part(t))
                        and t.qa_status != "通过(人工)"
                    )
                elif norm_mode == "qa_3d_below_pass":
                    should_check = (
                        t.qa_3d_score is not None
                        and t.qa_3d_score < self.cfg.qa_pass_score_threshold
                        and (not is_task_non_part(t))
                        and t.qa_status != "通过(人工)"
                    )
                elif norm_mode == "qa_3d_passed":
                    should_check = (
                        t.qa_3d_score is not None
                        and t.qa_3d_score >= self.cfg.qa_pass_score_threshold
                        and (not is_task_non_part(t))
                    )
                elif norm_mode == "qa_rework_failed":
                    should_check = int(t.rework_fail_count or 0) >= 1
                elif norm_mode == "qa_rework_stubborn":
                    should_check = int(t.rework_fail_count or 0) >= 2
                elif norm_mode == "qa_rework_awaiting":
                    should_check = is_task_rework_awaiting_qa(t)
                else:
                    continue
                it.setCheckState(Qt.CheckState.Checked if should_check else Qt.CheckState.Unchecked)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_selection_and_pipeline_counts()

    def _get_selected_visible_rows(self) -> List[int]:
        sel = self.tbl.selectionModel()
        if sel is None:
            return []
        rows = sorted({idx.row() for idx in sel.selectedRows()})
        return [r for r in rows if 0 <= r < len(self.tasks) and not self.tbl.isRowHidden(r)]

    def _get_selected_visible_tasks(self) -> List[TaskRecord]:
        return [self.tasks[r] for r in self._get_selected_visible_rows()]

    def _toggle_selected_rows_check(self) -> None:
        rows = self._get_selected_visible_rows()
        if not rows:
            return
        all_checked = all(
            (it := self.tbl.item(r, 0)) is not None and it.checkState() == Qt.CheckState.Checked
            for r in rows
        )
        new_state = Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            for r in rows:
                it = self.tbl.item(r, 0)
                if it is not None:
                    it.setCheckState(new_state)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_selection_and_pipeline_counts()

    def _set_tasks_checked(self, task_list: Sequence[TaskRecord], checked: bool) -> None:
        if not task_list:
            return
        target_state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            for t in task_list:
                r = self._find_task_row(t.task_id)
                if r >= 0 and not self.tbl.isRowHidden(r):
                    it = self.tbl.item(r, 0)
                    if it is not None:
                        it.setCheckState(target_state)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_selection_and_pipeline_counts()

    def _set_task_ids_checked(
        self,
        task_ids: Set[str],
        checked: bool,
        *,
        include_hidden: bool = True,
    ) -> int:
        if not task_ids:
            return 0
        target_state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        changed = 0
        self._populating_table = True
        self.tbl.blockSignals(True)
        try:
            for r, t in enumerate(self.tasks):
                if t.task_id not in task_ids:
                    continue
                if not include_hidden and self.tbl.isRowHidden(r):
                    continue
                it = self.tbl.item(r, 0)
                if it is not None:
                    if it.checkState() != target_state:
                        changed += 1
                    it.setCheckState(target_state)
        finally:
            self.tbl.blockSignals(False)
            self._populating_table = False
        self._refresh_selection_and_pipeline_counts()
        return changed

    def _resolve_quarantine_root(self) -> Path:
        return resolve_quarantine_root(
            active_package_root=self._active_package.root if self._active_package is not None else None,
            output_dir=self.cfg.output_dir,
        )

    def _resolve_trash_root(self) -> Path:
        return resolve_trash_root(
            active_package_root=self._active_package.root if self._active_package is not None else None,
            output_dir=self.cfg.output_dir,
        )

    def _sync_after_file_manager_mutation(self) -> None:
        self.task_map = {t.task_id: t for t in self.tasks}
        self._spec_valid_cache.clear()
        if self.current_task_id and self.current_task_id not in self.task_map:
            self.current_task_id = self.tasks[0].task_id if self.tasks else None
        self._rebuild_table(refresh_fs=True)
        self._refresh_quote_sync_bar()
        self._save_state()

    def _locate_task_by_id(self, task_id: str) -> None:
        if not task_id or task_id not in self.task_map:
            return
        self.current_task_id = task_id
        for row_idx, t in enumerate(self.tasks):
            if t.task_id == task_id:
                if self.tbl.isRowHidden(row_idx):
                    self._on_project_panel_filter_changed("all", "")
                self.tbl.selectRow(row_idx)
                it = self.tbl.item(row_idx, 0)
                if it is not None:
                    self.tbl.scrollToItem(it)
                self._show_task_details(t)
                break

    def _open_file_manager_dialog(self, initial_tab: int = 0) -> None:
        dlg = ProjectFileManagerDialog(
            active_package=self._active_package,
            tasks=self.tasks,
            trash_root=self._resolve_trash_root(),
            legacy_quarantine_root=self._resolve_quarantine_root(),
            initial_tab=initial_tab,
            palette=self._theme_palette,
            open_folder_cb=lambda p: self._open_path_external(p, Path(p).name),
            parent=self,
        )
        dlg.project_mutated.connect(self._sync_after_file_manager_mutation)
        dlg.locate_task_requested.connect(self._locate_task_by_id)
        dlg.exec()

    def _ui_create_source_folder(self, parent_rel: str = "") -> None:
        if self._active_package is None:
            return
        default_text = f"{parent_rel}/" if parent_rel else ""
        raw, ok = QInputDialog.getText(
            self,
            "新建文件夹",
            "输入相对于 00_原始图纸_Sources 的文件夹名称（支持多级路径）：",
            text=default_text,
        )
        if not ok or not raw.strip():
            return
        try:
            created = self._active_package.create_source_folder(raw.strip())
        except ProjectStoreError as exc:
            QMessageBox.warning(self, "新建文件夹失败", str(exc))
            return
        self.log(f"[目录管理] 已创建文件夹：{created}")
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=True)

    def _ui_rename_source_folder(self, old_rel: str) -> None:
        if self._active_package is None or not old_rel:
            return
        parts = old_rel.split("/")
        new_leaf, ok = QInputDialog.getText(
            self,
            "重命名文件夹",
            f"将「{old_rel}」重命名为（同步 Sources + Parts + Drawings + DB）：",
            text=parts[-1],
        )
        if not ok or not new_leaf.strip():
            return
        leaf_clean = new_leaf.strip()
        if "/" in leaf_clean or "\\" in leaf_clean:
            QMessageBox.warning(self, "重命名失败", "名称不能包含路径分隔符；如需移动请使用「移动文件夹」。")
            return
        new_rel = "/".join([*parts[:-1], leaf_clean])
        res = self._active_package.rename_or_move_folder(old_rel, new_rel, self.tasks)
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "重命名文件夹失败", errs or "操作未能完成。")
            return
        self.log(
            f"[目录管理] 已重命名 {old_rel} -> {new_rel}（移动文件 {res.get('moved_files', 0)}，更新任务 {res.get('updated_tasks', 0)}）"
        )
        self._sync_after_file_manager_mutation()

    def _ui_move_source_folder(self, old_rel: str) -> None:
        if self._active_package is None or not old_rel:
            return
        folders = self._active_package.list_source_folders(self.tasks)
        dest_parent = _prompt_target_folder(
            self,
            "移动文件夹",
            f"选择或输入「{old_rel}」的新目标父目录（同步 Sources + Parts + Drawings + DB）：",
            folders,
            allow_root=True,
        )
        if dest_parent is None:
            return
        leaf = old_rel.split("/")[-1]
        new_rel = f"{dest_parent}/{leaf}" if dest_parent else leaf
        res = self._active_package.rename_or_move_folder(old_rel, new_rel, self.tasks)
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移动文件夹失败", errs or "操作未能完成。")
            return
        self.log(
            f"[目录管理] 已移动 {old_rel} -> {new_rel}（移动文件 {res.get('moved_files', 0)}，更新任务 {res.get('updated_tasks', 0)}）"
        )
        self._sync_after_file_manager_mutation()

    def _ui_trash_source_folder(self, rel_folder: str) -> None:
        if self._active_package is None or not rel_folder:
            return
        ans = QMessageBox.question(
            self,
            "移入回收站",
            f"确认将文件夹「{rel_folder}」及其关联 3D/工程图移入回收站（99_回收站_Trash）吗？\n\n随时可还原。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = self._active_package.move_folder_to_trash(rel_folder, self.tasks)
        if res.get("status") == "error":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移入回收站失败", errs or "操作未能完成。")
            return
        if res.get("remaining_tasks") is not None:
            self.tasks = list(res["remaining_tasks"])
        self.log(
            f"[回收站] 已将文件夹「{rel_folder}」移入回收站（文件 {res.get('moved_count', 0)}，移除任务 {len(res.get('removed_task_ids') or ())}）"
        )
        self._sync_after_file_manager_mutation()

    def _ui_rename_task_source_file(self, task: TaskRecord) -> None:
        if self._active_package is None:
            return
        src = (task.source_path or task.image_path or "").strip()
        cur_name = Path(src).name if src else ""
        prompted = _prompt_rename_source_file(self, cur_name)
        if prompted is None:
            return
        new_name, sync_dno = prompted
        res = self._active_package.rename_task_source_file(
            task,
            new_name,
            self.tasks,
            update_drawing_number=sync_dno,
        )
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "重命名原图失败", errs or "操作未能完成。")
            return
        self.log(f"[文件管理] 已重命名原图：{cur_name} -> {res.get('new_filename')}")
        self._sync_after_file_manager_mutation()

    def _ui_move_tasks_to_folder(self, target_tasks: Sequence[TaskRecord]) -> None:
        if self._active_package is None or not target_tasks:
            return
        folders = self._active_package.list_source_folders(self.tasks)
        target = _prompt_target_folder(
            self,
            "移动到文件夹",
            f"将选中的 {len(target_tasks)} 个图纸及其 3D/工程图同步移动到目标目录：",
            folders,
            allow_root=True,
        )
        if target is None:
            return
        res = self._active_package.move_tasks_to_folder(target_tasks, target, self.tasks)
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移动失败", errs or "操作未能完成。")
            return
        self.log(
            f"[文件管理] 已移动 {len(target_tasks)} 项至「{target or '根目录 Sources'}」（同步文件 {res.get('moved_files', 0)}）"
        )
        self._sync_after_file_manager_mutation()

    def _ui_trash_tasks(self, target_tasks: Sequence[TaskRecord]) -> None:
        if self._active_package is None or not target_tasks:
            return
        ans = QMessageBox.question(
            self,
            "移入回收站",
            f"确认将选中的 {len(target_tasks)} 项原图及其关联 3D/工程图移入回收站（99_回收站_Trash，可还原）吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = self._active_package.move_tasks_to_trash(target_tasks, self.tasks, reason="manual_delete")
        if res.get("status") == "error":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移入回收站失败", errs or "操作未能完成。")
            return
        if res.get("remaining_tasks") is not None:
            self.tasks = list(res["remaining_tasks"])
        self.log(
            f"[回收站] 已移入 {res.get('moved_count', 0)} 个文件，移除任务 {len(res.get('removed_task_ids') or ())} 项。"
        )
        self._sync_after_file_manager_mutation()

    def _disk_model_search_dirs(self) -> List[Path]:
        raw_dirs: List[Path] = []
        if self._active_package is not None:
            raw_dirs.extend([self._active_package.parts_dir, self._active_package.drawings_dir])
        else:
            raw_dirs.extend([self.cfg.resolve_parts_dir(), self.cfg.resolve_drawings_dir()])
            if (self.cfg.output_dir or "").strip():
                raw_dirs.append(Path(self.cfg.output_dir))
        out: List[Path] = []
        seen: Set[str] = set()
        for d in raw_dirs:
            try:
                if not d.is_dir():
                    continue
                canon = canonicalize_path(d)
                if not canon:
                    continue
                key = os.path.normcase(canon)
                if key not in seen:
                    seen.add(key)
                    out.append(Path(canon))
            except (OSError, ValueError):
                continue
        return out

    def _on_quarantine_restored(self, res: RestoreQuarantineReport) -> None:
        self.log(f"[回收站还原] {res.summary_line()} ({res.batch_dir})")
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=True)

    def _open_or_restore_quarantine(self) -> None:
        self._open_file_manager_dialog(initial_tab=1)

    @staticmethod
    def _is_path_under_dir(path_str: str, ancestor_str: str) -> bool:
        c_path = canonicalize_path(path_str)
        c_anc = canonicalize_path(ancestor_str)
        if not c_path or not c_anc:
            return False
        try:
            return os.path.commonpath([os.path.normcase(c_path), os.path.normcase(c_anc)]) == os.path.normcase(c_anc)
        except ValueError:
            return False

    def _open_duplicate_check_dialog(self) -> None:
        report = self._refresh_duplicate_report()
        q_root = self._resolve_trash_root()
        legacy_q_root = self._resolve_quarantine_root()
        disk_report = find_duplicate_disk_models(
            self._disk_model_search_dirs(),
            all_tasks=self.tasks,
            quarantine_root=q_root,
        )
        batches = list_trash_batches(q_root, legacy_quarantine_root=legacy_q_root)
        if not report.groups and not disk_report.groups and not batches:
            QMessageBox.information(
                self,
                "图纸查重与去重",
                "当前未发现疑似重复图纸或重复 3D 模型/工程图，回收站暂无批次。",
            )
            return

        dlg_kwargs: Dict[str, object] = {
            "parent": self,
            "palette": self._theme_palette,
        }
        opt_dlg_kwargs: Dict[str, object] = {
            "disk_model_report": disk_report,
            "quarantine_root": q_root,
            "legacy_quarantine_root": legacy_q_root,
            "open_folder_cb": lambda p: self._open_path_external(p, "回收站"),
        }
        try:
            dlg_params = inspect.signature(DuplicateCheckDialog.__init__).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in dlg_params.values())
            for k, v in opt_dlg_kwargs.items():
                if has_var_kw or k in dlg_params:
                    dlg_kwargs[k] = v
        except (TypeError, ValueError):
            dlg_kwargs.update(opt_dlg_kwargs)

        dlg = DuplicateCheckDialog(report, self.task_map, **dlg_kwargs)
        restored_sig = getattr(dlg, "quarantine_restored", None)
        if restored_sig is not None and hasattr(restored_sig, "connect"):
            restored_sig.connect(self._on_quarantine_restored)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        action = dlg.selected_action
        if not action:
            return

        if action == "quarantine_disk_models":
            disk_groups = (
                dlg.resolved_disk_model_groups()
                if callable(getattr(dlg, "resolved_disk_model_groups", None))
                else list(disk_report.groups)
            )
            if not disk_groups:
                return

            active_sw_ids: Set[str] = set()
            if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
                active_sw_ids = set(self.sw_worker.active_build_task_ids())

            active_protected_norms: Set[str] = set()
            for t in self.tasks:
                if self._is_task_active(t) or t.task_id in active_sw_ids:
                    for attr in (
                        "source_path",
                        "image_path",
                        "dxf_path",
                        "part_crop_path",
                        "part_path",
                        "step_path",
                        "drawing_path",
                        "pdf_path",
                        "dwg_path",
                        "preview_3d_path",
                        "preview_drw_path",
                    ):
                        val = (getattr(t, attr, "") or "").strip()
                        if val:
                            canon = canonicalize_path(val)
                            if canon:
                                active_protected_norms.add(os.path.normcase(canon))

            filtered_disk_groups: List[DiskModelDuplicateGroup] = []
            skipped_active_paths: List[str] = []
            for grp in disk_groups:
                kept_dups: List[str] = []
                for dp in grp.duplicate_paths:
                    c_dp = canonicalize_path(dp)
                    norm_dp = os.path.normcase(c_dp) if c_dp else ""
                    if norm_dp and norm_dp in active_protected_norms:
                        skipped_active_paths.append(dp)
                    else:
                        kept_dups.append(dp)
                filtered_disk_groups.append(
                    DiskModelDuplicateGroup(
                        group_id=grp.group_id,
                        match_tier=grp.match_tier,
                        match_label=grp.match_label,
                        match_key=grp.match_key,
                        ext=grp.ext,
                        canonical_path=grp.canonical_path,
                        member_files=list(grp.member_files),
                        duplicate_paths=kept_dups,
                    )
                )

            if skipped_active_paths:
                self.log(
                    f"[重复模型隔离] 跳过 {len(skipped_active_paths)} 个正被执行中任务使用的模型/工程图文件。"
                )

            disk_search_dirs = self._disk_model_search_dirs()
            q_rep = quarantine_disk_model_duplicates(
                filtered_disk_groups,
                q_root,
                all_tasks=self.tasks,
                active_package_root=self._active_package.root if self._active_package is not None else None,
                stop_roots=disk_search_dirs,
            )

            moved_orig_norms: Set[str] = set()
            for entry in q_rep.moved_entries:
                canon = canonicalize_path(entry.original_path)
                if canon:
                    moved_orig_norms.add(os.path.normcase(canon))
                moved_orig_norms.add(os.path.normcase(os.path.abspath(entry.original_path)))

            if moved_orig_norms:
                for t in self.tasks:
                    for attr in (
                        "part_path",
                        "step_path",
                        "drawing_path",
                        "pdf_path",
                        "dwg_path",
                        "preview_3d_path",
                        "preview_drw_path",
                    ):
                        val = (getattr(t, attr, "") or "").strip()
                        if not val:
                            continue
                        c_val = canonicalize_path(val)
                        if (c_val and os.path.normcase(c_val) in moved_orig_norms) or (
                            os.path.normcase(os.path.abspath(val)) in moved_orig_norms
                        ):
                            setattr(t, attr, "")

            self._rebuild_table(refresh_fs=True)
            self._save_state()
            self.log(f"[重复模型隔离] {q_rep.summary_line()}")
            if q_rep.moved_entries and q_rep.batch_dir:
                ans = QMessageBox.question(
                    self,
                    "重复 3D 模型与工程图已移入回收站",
                    f"{q_rep.summary_line()}\n\n"
                    f"回收站批次目录：{q_rep.batch_dir}\n"
                    "随时可在「工具 -> 打开 / 管理回收站 (99_回收站_Trash)...」中一键还原。\n\n"
                    "是否立即打开回收站目录查看？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans == QMessageBox.StandardButton.Yes:
                    self._open_path_external(str(q_root), "回收站")
            elif q_rep.skipped_locked:
                QMessageBox.warning(self, "重复模型隔离", q_rep.summary_line())
            else:
                QMessageBox.information(self, "重复模型隔离", q_rep.summary_line())
            return

        resolved_groups = dlg.resolved_groups()
        if not resolved_groups:
            return

        if action == "quarantine_duplicates":
            iso_sources, iso_models, remove_tasks = (
                dlg.quarantine_options()
                if callable(getattr(dlg, "quarantine_options", None))
                else (True, True, True)
            )
            if not iso_sources and not iso_models:
                return

            active_sw_ids = set()
            if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
                active_sw_ids = set(self.sw_worker.active_build_task_ids())

            skipped_active_ids: Set[str] = set()
            skipped_active_tasks: List[TaskRecord] = []
            filtered_groups: List[DuplicateGroup] = []
            for grp in resolved_groups:
                kept_dup_ids: List[str] = []
                for did in grp.duplicate_task_ids:
                    t = self.task_map.get(did)
                    if t is None:
                        continue
                    if self._is_task_active(t) or did in active_sw_ids:
                        if did not in skipped_active_ids:
                            skipped_active_ids.add(did)
                            skipped_active_tasks.append(t)
                    else:
                        kept_dup_ids.append(did)
                filtered_groups.append(
                    DuplicateGroup(
                        group_id=grp.group_id,
                        match_tier=grp.match_tier,
                        match_label=grp.match_label,
                        match_key=grp.match_key,
                        canonical_task_id=grp.canonical_task_id,
                        member_task_ids=[grp.canonical_task_id, *kept_dup_ids],
                        duplicate_task_ids=kept_dup_ids,
                    )
                )

            if skipped_active_tasks:
                skipped_labels = "、".join(
                    (t.drawing_number or Path(t.source_path or t.image_path).name or t.task_id)
                    for t in skipped_active_tasks[:5]
                )
                extra = f" 等共 {len(skipped_active_tasks)} 项" if len(skipped_active_tasks) > 5 else ""
                self.log(
                    f"[重复文件隔离] 跳过 {len(skipped_active_tasks)} 项正在执行/排队中的重复副本：{skipped_labels}{extra}。"
                )

            # Temporary folder mode confirmation when isolating source drawings outside output_dir
            if self._active_package is None and iso_sources:
                canonical_ids = {g.canonical_task_id for g in filtered_groups if g.canonical_task_id}
                external_sources: List[str] = []
                for grp in filtered_groups:
                    for did in grp.duplicate_task_ids:
                        if did in canonical_ids:
                            continue
                        dup_t = self.task_map.get(did)
                        if dup_t is None:
                            continue
                        src_raw = (dup_t.source_path or "").strip()
                        if not src_raw and (dup_t.source_kind or "").strip().lower() == "image":
                            src_raw = (dup_t.image_path or "").strip()
                        if src_raw and os.path.isfile(src_raw) and not self._is_path_under_dir(src_raw, self.cfg.output_dir):
                            external_sources.append(src_raw)
                if external_sources:
                    confirm = QMessageBox.question(
                        self,
                        "确认移入回收站",
                        f"当前处于临时/目录模式，将把 {len(external_sources)} 份位于输出目录之外的重复原始图纸移入回收站：\n"
                        f"{q_root}\n\n"
                        "各组主本与共享文件受严格保护不会被移动，且随时可在「工具 -> 打开 / 管理回收站 (99_回收站_Trash)...」中一键还原回原位置。\n\n"
                        "是否继续移入回收站？",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.Yes,
                    )
                    if confirm != QMessageBox.StandardButton.Yes:
                        return

            q_rep = quarantine_duplicate_tasks(
                filtered_groups,
                self.tasks,
                q_root,
                isolate_sources=iso_sources,
                isolate_models=iso_models,
                active_package_root=self._active_package.root if self._active_package is not None else None,
            )

            removed_count = 0
            if remove_tasks and q_rep.removed_task_ids:
                removable_ids = {
                    tid
                    for tid in q_rep.removed_task_ids
                    if tid in self.task_map and tid not in skipped_active_ids
                }
                if removable_ids:
                    removed_count = len(removable_ids)
                    self.tasks = [x for x in self.tasks if x.task_id not in removable_ids]
                    for tid in removable_ids:
                        self.task_map.pop(tid, None)
                        self._spec_valid_cache.pop(tid, None)
                        self._pending_reanalyze_snapshots.pop(tid, None)
                        self._qa_repair_pending_build.discard(tid)
                        self._default_unchecked_task_ids.discard(tid)
                        self._auto_filename_skipped_ids.discard(tid)
                    if self.current_task_id in removable_ids:
                        self.current_task_id = self.tasks[0].task_id if self.tasks else None

            self._rebuild_table(refresh_fs=True)
            self._save_state()
            rem_note = f"；并从任务列表移除了 {removed_count} 份重复副本" if removed_count else ""
            self.log(f"[重复文件隔离] {q_rep.summary_line()}{rem_note}。")

            if q_rep.moved_entries and q_rep.batch_dir:
                ans = QMessageBox.question(
                    self,
                    "重复文件已移入回收站",
                    f"{q_rep.summary_line()}{rem_note}\n\n"
                    f"回收站批次目录：{q_rep.batch_dir}\n"
                    "随时可在「工具 -> 打开 / 管理回收站 (99_回收站_Trash)...」中一键还原。\n\n"
                    "是否立即打开回收站目录查看？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans == QMessageBox.StandardButton.Yes:
                    self._open_path_external(str(q_root), "回收站")
            elif q_rep.skipped_locked:
                QMessageBox.warning(self, "重复文件隔离", f"{q_rep.summary_line()}{rem_note}")
            else:
                QMessageBox.information(self, "重复文件隔离", f"{q_rep.summary_line()}{rem_note}")
            return

        if action == "reuse_and_uncheck":
            ordered_groups = order_groups_for_propagation(resolved_groups)
            reused_ids: Set[str] = set()
            all_dup_ids: Set[str] = set()
            for grp in ordered_groups:
                master = self.task_map.get(grp.canonical_task_id)
                for did in grp.duplicate_task_ids:
                    dup = self.task_map.get(did)
                    if dup is None:
                        continue
                    all_dup_ids.add(did)
                    if master is not None and reuse_canonical_spec_on_duplicate(master, dup):
                        reused_ids.add(did)
                        self._spec_valid_cache.pop(did, None)
                    else:
                        dup.tags = normalize_task_tags([*dup.tags, DUPLICATE_TAG])
            self._set_task_ids_checked(all_dup_ids, False, include_hidden=True)
            self._rebuild_table(refresh_fs=False)
            self._save_state()
            self.log(
                f"[图纸查重] 已为 {len(reused_ids)} 份重复副本复用主本规格，"
                f"并取消勾选且标记共 {len(all_dup_ids)} 份副本（「{DUPLICATE_TAG}」）。"
            )
            return

        if action == "uncheck_and_tag":
            all_dup_ids = set()
            for grp in resolved_groups:
                for did in grp.duplicate_task_ids:
                    dup = self.task_map.get(did)
                    if dup is None:
                        continue
                    all_dup_ids.add(did)
                    dup.tags = normalize_task_tags([*dup.tags, DUPLICATE_TAG])
            self._set_task_ids_checked(all_dup_ids, False, include_hidden=True)
            self._rebuild_table(refresh_fs=False)
            self._save_state()
            self.log(
                f"[图纸查重] 已取消勾选并标记 {len(all_dup_ids)} 份重复副本（「{DUPLICATE_TAG}」），主本保持不变。"
            )
            return

        if action == "remove_duplicates":
            candidate_dup_ids: Set[str] = set()
            for grp in resolved_groups:
                for did in grp.duplicate_task_ids:
                    if did in self.task_map:
                        candidate_dup_ids.add(did)

            active_sw_ids: Set[str] = set()
            if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
                active_sw_ids = set(self.sw_worker.active_build_task_ids())

            removable_ids: Set[str] = set()
            skipped_active: List[TaskRecord] = []
            for did in candidate_dup_ids:
                t = self.task_map.get(did)
                if t is None:
                    continue
                if self._is_task_active(t) or did in active_sw_ids:
                    skipped_active.append(t)
                else:
                    removable_ids.add(did)

            if skipped_active:
                skipped_labels = "、".join(
                    (t.drawing_number or Path(t.source_path or t.image_path).name or t.task_id)
                    for t in skipped_active[:5]
                )
                extra = f" 等共 {len(skipped_active)} 项" if len(skipped_active) > 5 else ""
                self.log(
                    f"[图纸查重] 跳过 {len(skipped_active)} 项正在执行/排队中的重复副本未移除：{skipped_labels}{extra}。"
                )

            if removable_ids:
                self.tasks = [x for x in self.tasks if x.task_id not in removable_ids]
                for tid in removable_ids:
                    self.task_map.pop(tid, None)
                    self._spec_valid_cache.pop(tid, None)
                    self._pending_reanalyze_snapshots.pop(tid, None)
                    self._qa_repair_pending_build.discard(tid)
                    self._default_unchecked_task_ids.discard(tid)
                    self._auto_filename_skipped_ids.discard(tid)
                if self.current_task_id in removable_ids:
                    self.current_task_id = self.tasks[0].task_id if self.tasks else None
                self._rebuild_table(refresh_fs=False)
                self._save_state()
                self.log(
                    f"[图纸查重] 已从任务列表移除 {len(removable_ids)} 份重复副本（保留各组主本，未删除任何磁盘文件）。"
                )
            return

        if action == "filter_in_main":
            self._panel_filter_kind = "status"
            self._panel_filter_value = "duplicate"
            self._refresh_project_panel(apply_if_changed=False, refresh_fs=False)
            self._apply_table_filter()
            self.log(
                f"[图纸查重] 已在主列表筛选显示 {len(self._duplicate_report.all_involved_task_ids)} 项疑似重复图纸。"
            )

    def _set_tasks_custom_group(self, task_list: Sequence[TaskRecord], group_name: str) -> int:
        cleaned = (group_name or "").strip()
        updated = 0
        for t in task_list:
            if t.custom_group != cleaned:
                t.custom_group = cleaned
                updated += 1
            r = self._find_task_row(t.task_id)
            if r >= 0:
                self._populate_row(r, t, keep_checked=True)
        self._refresh_group_filter_items()
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=False)
        self._apply_table_filter()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._save_state()
        if updated:
            grp_desc = cleaned if cleaned else "（清空自定义分组）"
            self.log(f"[文档分组] 已将 {updated} 项图纸的自定义分组更新为：{grp_desc}")
        return updated

    def _apply_tasks_tags(
        self,
        task_list: Sequence[TaskRecord],
        tags: Sequence[str],
        mode: str = "append",
    ) -> int:
        updated = 0
        for t in task_list:
            new_tags = TagEditDialog.apply_tags_to_list(t.tags, tags, mode)
            if new_tags != t.tags:
                t.tags = new_tags
                updated += 1
            r = self._find_task_row(t.task_id)
            if r >= 0:
                self._populate_row(r, t, keep_checked=True)
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=False)
        self._apply_table_filter()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._save_state()
        if updated:
            self.log(f"[文档标记] 已更新 {updated} 项图纸的文档标签（模式={mode}）。")
        return updated

    def _sync_excluded_package_dir(self) -> Optional[Dict[str, object]]:
        """Reconcile excluded/non-part task files with the package excluded directory."""
        if self._active_package is None or not self._active_package.is_package_mode():
            msg = "当前为普通目录模式，未启用项目包屏蔽与非零件归档目录（文件保留原位不移动）。"
            self.log(f"[屏蔽目录同步] {msg}")
            QMessageBox.information(self, "整理同步屏蔽与非零件目录", msg)
            return None
        res = self._active_package.sync_excluded_package_files(self.tasks)
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=True)
        self._apply_table_filter()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._save_state()
        summary = (
            f"同步完成：归档 {res.get('moved_count', 0)} 项 | "
            f"恢复 {res.get('restored_count', 0)} 项 | "
            f"共享保护 {res.get('protected_count', 0)} 项 | "
            f"冲突跳过 {res.get('collision_count', 0)} 项 | "
            f"错误 {res.get('error_count', 0)} 项"
        )
        self.log(f"[屏蔽目录同步] {summary}")
        if int(res.get("error_count", 0) or 0) > 0 or int(res.get("collision_count", 0) or 0) > 0:
            QMessageBox.warning(self, "整理同步屏蔽与非零件目录", summary)
        else:
            QMessageBox.information(self, "整理同步屏蔽与非零件目录", summary)
        return res

    def _set_tasks_manual_non_part(self, task_list: Sequence[TaskRecord], is_non_part: bool) -> int:
        changed = 0
        reset_tasks: List[TaskRecord] = []
        pkg_mode = self._active_package is not None and self._active_package.is_package_mode()
        fs_touched = False
        moved_cnt = 0
        restored_cnt = 0
        protected_cnt = 0
        collision_cnt = 0
        err_cnt = 0
        for t in task_list:
            self._auto_filename_skipped_ids.discard(t.task_id)
            if is_non_part:
                if not t.manual_non_part or t.sw_status != SW_STATUS_SKIPPED:
                    t.manual_non_part = True
                    if not is_task_analyzed_complete(t) and "非零件图" not in (t.analyze_status or ""):
                        t.analyze_status = "已跳过(非零件图)"
                    if not has_completed_sw_artifacts(t):
                        t.sw_status = SW_STATUS_SKIPPED
                        t.qa_status = SW_STATUS_SKIPPED
                    if "非零件图" not in (t.notes or ""):
                        t.notes = "已人工标记为非零件图（跳过识图与 3D 建模）"
                    changed += 1
                if pkg_mode and self._active_package is not None:
                    res = self._active_package.move_task_to_excluded(t, self.tasks)
                    m_n = len(res.get("moved") or [])
                    moved_cnt += m_n
                    protected_cnt += len(res.get("protected") or [])
                    err_cnt += len(res.get("errors") or [])
                    if m_n:
                        fs_touched = True
                r = self._find_task_row(t.task_id)
                if r >= 0:
                    self._populate_row(r, t, keep_checked=False, chk_state=Qt.CheckState.Unchecked)
            else:
                spec = t.get_spec()
                was_np = t.manual_non_part or is_non_part_spec(spec) or ("跳过" in (t.sw_status or ""))
                if was_np:
                    t.manual_non_part = False
                    if is_non_part_spec(spec):
                        t.spec_json = ""
                        t.custom_script = ""
                        self._spec_valid_cache.pop(t.task_id, None)
                        t.analyze_status = "待识图"
                        t.sw_status = "待建模"
                        t.qa_status = "未质检"
                        t.notes = "已人工恢复按零件处理，请重新识图"
                        reset_tasks.append(t)
                    else:
                        if "跳过" in (t.analyze_status or ""):
                            if not _restore_prior_complete_status_if_valid(t, require_custom_script=False):
                                t.analyze_status = "待识图"
                        if t.sw_status == SW_STATUS_SKIPPED:
                            t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
                        if t.qa_status == SW_STATUS_SKIPPED:
                            t.qa_status = "未质检"
                        if "文件名预筛" in (t.notes or "") or "人工标记为非零件图" in (t.notes or ""):
                            t.notes = "已人工恢复按零件处理"
                    changed += 1
                if pkg_mode and self._active_package is not None:
                    res = self._active_package.restore_task_from_excluded(t, self.tasks)
                    r_n = len(res.get("restored") or [])
                    restored_cnt += r_n
                    collision_cnt += len(res.get("collisions") or [])
                    protected_cnt += len(res.get("protected") or [])
                    err_cnt += len(res.get("errors") or [])
                    if r_n:
                        fs_touched = True
                r = self._find_task_row(t.task_id)
                if r >= 0:
                    self._populate_row(r, t, keep_checked=True)
        self._refresh_project_panel(apply_if_changed=False, refresh_fs=fs_touched)
        self._apply_table_filter()
        self._update_stats()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._save_state()
        if reset_tasks and self._active_package is None:
            with self._save_state_commit_lock:
                reset_warnings = sync_folder_manifests_for_tasks(
                    reset_tasks,
                    output_dir=self.cfg.output_dir,
                    bom_path=self._last_bom_path,
                    protect_rich=False,
                )
            for folder_str, err_msg in reset_warnings:
                norm_f = os.path.normcase(os.path.abspath(folder_str))
                if norm_f not in self._warned_readonly_folders:
                    self._warned_readonly_folders.add(norm_f)
                    self.log(
                        f"[目录清单跳过] 无法写入 {folder_str} 的 .bp2sw_folder.json（可能为只读目录）：{err_msg}"
                    )
        if changed:
            action_txt = "标记为非零件图（跳过建模）" if is_non_part else "恢复按零件处理"
            extra = ""
            if pkg_mode:
                if is_non_part and (moved_cnt or protected_cnt or err_cnt):
                    extra = f"（已归档 {moved_cnt} 份，共享保护 {protected_cnt} 份，错误 {err_cnt} 项）"
                elif (not is_non_part) and (restored_cnt or collision_cnt or err_cnt):
                    extra = f"（已恢复 {restored_cnt} 份，冲突跳过 {collision_cnt} 份，错误 {err_cnt} 项）"
            self.log(f"[分类调整] 已将 {changed} 项图纸{action_txt}{extra}。")
        return changed

    def _prompt_set_custom_group(self, task_list: Sequence[TaskRecord]) -> None:
        if not task_list:
            return
        existing_groups = sorted({t.effective_group() for t in self.tasks if t.effective_group()})
        items = [""] + existing_groups
        cur_default = task_list[0].custom_group if len(task_list) == 1 else ""
        cur_idx = items.index(cur_default) if cur_default in items else 0
        text, ok = QInputDialog.getItem(
            self,
            f"设置自定义分组 ({len(task_list)})",
            "请选择已有分组或直接输入新分组名称（留空则清空自定义分组并回退原目录分组）：",
            items,
            cur_idx,
            True,
        )
        if not ok:
            return
        self._set_tasks_custom_group(task_list, text)

    def _prompt_edit_tags(self, task_list: Sequence[TaskRecord]) -> None:
        if not task_list:
            return
        init_tags = list(task_list[0].tags) if len(task_list) == 1 else []
        dlg = TagEditDialog(
            task_count=len(task_list),
            initial_tags=init_tags,
            parent=self,
            palette=self._theme_palette,
        )
        try:
            if not dlg.exec():
                return
            mode = dlg.selected_mode()
            tags = dlg.selected_tags()
        finally:
            dlg.deleteLater()
        self._apply_tasks_tags(task_list, tags, mode=mode)

    def _prompt_set_custom_group_for_current(self) -> None:
        if self.current_task_id and self.current_task_id in self.task_map:
            self._prompt_set_custom_group([self.task_map[self.current_task_id]])

    def _prompt_edit_tags_for_current(self) -> None:
        if self.current_task_id and self.current_task_id in self.task_map:
            self._prompt_edit_tags([self.task_map[self.current_task_id]])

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
        sel_rows = self._get_selected_visible_rows()
        if not sel_rows:
            tid = self.current_task_id
            if not tid or tid not in self.task_map:
                return
            row_idx = self._find_task_row(tid)
            if row_idx < 0 or self.tbl.isRowHidden(row_idx):
                return
            sel_rows = [row_idx]

        to_remove = [self.tasks[r] for r in sel_rows]
        if len(to_remove) > 1:
            active_cnt = sum(1 for t in to_remove if self._is_task_active(t))
            extra = f"（其中 {active_cnt} 项正在执行或排队中）" if active_cnt else ""
            ans = QMessageBox.question(
                self,
                "确认批量移除任务",
                f"确定从列表移除选中的 {len(to_remove)} 项任务{extra}？\n（不会删除已生成的 SolidWorks 文件）",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        else:
            t = to_remove[0]
            if self._is_task_active(t):
                ans = QMessageBox.question(
                    self,
                    "确认移除运行中任务",
                    f"任务 {t.drawing_number or t.task_id} 当前正在执行或排队中，确定从列表移除？\n（不会删除已生成的 SolidWorks 文件）",
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return

        first_row = sel_rows[0]
        remove_ids = {t.task_id for t in to_remove}
        self.tasks = [x for x in self.tasks if x.task_id not in remove_ids]
        for tid in remove_ids:
            self.task_map.pop(tid, None)
            self._spec_valid_cache.pop(tid, None)
            self._pending_reanalyze_snapshots.pop(tid, None)
            self._qa_repair_pending_build.discard(tid)
            self._default_unchecked_task_ids.discard(tid)
            self._auto_filename_skipped_ids.discard(tid)
        if self.tasks:
            next_idx = min(max(0, first_row), len(self.tasks) - 1)
            self.current_task_id = self.tasks[next_idx].task_id
        else:
            self.current_task_id = None
            self._user_cleared_all_tasks = True
        self._rebuild_table()
        self._save_state()
        if len(to_remove) == 1:
            self.log(f"已从列表移除任务：{to_remove[0].drawing_number or to_remove[0].task_id}")
        else:
            self.log(f"已从列表批量移除 {len(to_remove)} 项任务。")

    def _clear_tasks(self):
        if not self.tasks:
            return
        ans = QMessageBox.question(self, "确认清空", "确定清空当前任务列表？（不会删除已生成的 SolidWorks 文件）")
        if ans == QMessageBox.StandardButton.Yes:
            self.tasks.clear()
            self.task_map.clear()
            self._spec_valid_cache.clear()
            self._pending_reanalyze_snapshots.clear()
            self._qa_repair_pending_build.clear()
            self._default_unchecked_task_ids.clear()
            self._auto_filename_skipped_ids.clear()
            self.current_task_id = None
            self._user_cleared_all_tasks = True
            self._rebuild_table()
            self._save_state()

    def _show_table_context_menu(self, pos):
        row = self.tbl.rowAt(pos.y())
        if row < 0 or row >= len(self.tasks) or self.tbl.isRowHidden(row):
            return
        sel_rows = self._get_selected_visible_rows()
        if row not in sel_rows:
            self.tbl.selectRow(row)
            sel_rows = self._get_selected_visible_rows()
        sel_tasks = [self.tasks[r] for r in sel_rows]
        if not sel_tasks:
            sel_tasks = [self.tasks[row]]
        t = self.tasks[row]
        self.current_task_id = t.task_id
        n_sel = len(sel_tasks)

        menu = QMenu(self)
        sw_busy = self._is_sw_build_active()

        # Batch check / uncheck
        menu.addAction(
            f"勾选选中项 ({n_sel})",
            lambda _c=False, ts=list(sel_tasks): self._set_tasks_checked(ts, True),
        )
        menu.addAction(
            f"取消勾选选中项 ({n_sel})",
            lambda _c=False, ts=list(sel_tasks): self._set_tasks_checked(ts, False),
        )
        menu.addSeparator()

        # Custom grouping, document tags & non-part classification toggle
        menu.addAction(
            f"设置自定义分组 ({n_sel})...",
            lambda _c=False, ts=list(sel_tasks): self._prompt_set_custom_group(ts),
        )
        menu.addAction(
            f"管理文档标记 / 标签 ({n_sel})...",
            lambda _c=False, ts=list(sel_tasks): self._prompt_edit_tags(ts),
        )
        act_mark_np = menu.addAction(
            f"标记为非零件图 (跳过建模) ({n_sel})",
            lambda _c=False, ts=list(sel_tasks): self._set_tasks_manual_non_part(ts, True),
        )
        act_mark_np.setEnabled(any(not is_task_non_part(x) for x in sel_tasks))
        act_restore_part = menu.addAction(
            f"恢复按零件处理 ({n_sel})",
            lambda _c=False, ts=list(sel_tasks): self._set_tasks_manual_non_part(ts, False),
        )
        act_restore_part.setEnabled(any(is_task_non_part(x) or "跳过" in (x.sw_status or "") for x in sel_tasks))

        menu.addSeparator()

        mod_tasks = [x for x in sel_tasks if x.md5_state == "modified"]
        if mod_tasks:
            md5_lbl = (
                "沿用旧规格并更新MD5"
                if len(mod_tasks) == 1
                else f"沿用旧规格并更新MD5 ({len(mod_tasks)})"
            )
            menu.addAction(
                md5_lbl,
                lambda _c=False, tids=[x.task_id for x in mod_tasks]: [self.accept_modified_task(i) for i in tids],
            )
            menu.addSeparator()

        if n_sel == 1:
            ai_label = (
                "重新 AI 识图（强制重识）"
                if (is_task_analyzed_complete(t) or "已缓存" in t.analyze_status)
                else "单张识图"
            )
            act_ai = menu.addAction(ai_label, self._run_single_analyze)
            act_ai.setEnabled(bool(t.image_path) and os.path.exists(t.image_path) and not is_task_non_part(t))
            sw_label = "单张 SW 建模出图（优先插队）" if sw_busy else "单张 SW 建模出图"
            act_sw = menu.addAction(sw_label, self._run_single_sw)
            act_sw.setEnabled(t.get_spec() is not None and not is_task_non_part(t))
            act_redrw = menu.addAction("仅重出工程图（复用3D·0 Token）", self._run_single_redraw_only)
            act_redrw.setEnabled(
                t.get_spec() is not None
                and not is_task_non_part(t)
                and bool(t.part_path)
                and os.path.isfile(t.part_path)
            )
            act_qa = menu.addAction("单张视觉质检", self._run_single_qa)
            act_qa.setEnabled(
                bool(t.preview_drw_path) and os.path.exists(t.preview_drw_path)
                and bool(t.image_path) and os.path.exists(t.image_path)
                and not is_task_non_part(t)
            )
            menu.addAction(
                "查看视觉质检评分详情...",
                lambda _c=False, task=t: self._open_qa_detail_dialog(task),
            )
            act_patch = menu.addAction("局部补修", self._run_single_patch_rework)
            act_patch.setEnabled(self._can_patch_task(t))
            act_rework = menu.addAction("全量返工", self._run_single_rework)
            act_rework.setEnabled(self._can_rework_task(t))
            act_mark_pass = menu.addAction("标记质检通过", self._mark_qa_passed_manually)
            act_mark_pass.setEnabled((not is_task_non_part(t)) and (bool(t.preview_drw_path) or is_qa_failed(t.qa_status)))
        else:
            ai_elig = [x for x in sel_tasks if x.image_path and os.path.exists(x.image_path) and not is_task_non_part(x)]
            sw_elig = [x for x in sel_tasks if x.get_spec() is not None and not is_task_non_part(x)]
            qa_elig = [
                x for x in sel_tasks
                if x.preview_drw_path and os.path.exists(x.preview_drw_path)
                and x.image_path and os.path.exists(x.image_path)
                and not is_task_non_part(x)
            ]
            rw_elig = [x for x in sel_tasks if self._can_rework_task(x)]
            patch_elig = [x for x in sel_tasks if self._can_patch_task(x)]
            act_ai = menu.addAction(
                f"AI 识图选中项 ({len(ai_elig)})",
                lambda _c=False, ts=list(ai_elig): self._dispatch_analyze(ts),
            )
            act_ai.setEnabled(bool(ai_elig))
            act_sw = menu.addAction(
                f"SW 建模出图选中项 ({len(sw_elig)})",
                lambda _c=False, ts=list(sw_elig): self._dispatch_sw(ts),
            )
            act_sw.setEnabled(bool(sw_elig))
            act_qa = menu.addAction(
                f"视觉质检选中项 ({len(qa_elig)})",
                lambda _c=False, ts=list(qa_elig): self._dispatch_qa(ts),
            )
            act_qa.setEnabled(bool(qa_elig))
            act_patch = menu.addAction(
                f"局部补修选中项 ({len(patch_elig)})",
                lambda _c=False, ts=list(patch_elig): self._patch_rework_tasks(ts),
            )
            act_patch.setEnabled(bool(patch_elig))
            act_rework = menu.addAction(
                f"全量返工选中项 ({len(rw_elig)})",
                lambda _c=False, ts=list(rw_elig): self._rework_tasks(ts),
            )
            act_rework.setEnabled(bool(rw_elig))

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

        if self._active_package is not None:
            menu.addSeparator()
            if n_sel == 1:
                act_ren = menu.addAction(
                    "重命名原图...",
                    lambda _c=False, task=t: self._ui_rename_task_source_file(task),
                )
                act_ren.setEnabled(bool(src_path) and os.path.exists(src_path))
            mv_lbl = f"移动到文件夹 ({n_sel})..." if n_sel > 1 else "移动到文件夹..."
            menu.addAction(
                mv_lbl,
                lambda _c=False, ts=list(sel_tasks): self._ui_move_tasks_to_folder(ts),
            )
            tr_lbl = f"移入回收站 (可还原) ({n_sel})" if n_sel > 1 else "移入回收站 (可还原)"
            menu.addAction(
                tr_lbl,
                lambda _c=False, ts=list(sel_tasks): self._ui_trash_tasks(ts),
            )

        menu.addSeparator()
        queue_prio_elig = [x for x in sel_tasks if not is_task_non_part(x)]
        act_q_prio = menu.addAction(
            f"加入队列 (置顶优先) ({len(queue_prio_elig)})" if len(sel_tasks) > 1 else "加入队列 (置顶优先)",
            lambda _c=False, ts=list(queue_prio_elig): self._enqueue_selected_priority(ts),
        )
        act_q_prio.setEnabled(bool(queue_prio_elig))
        pending_q_items = self._find_pending_queue_items_for_tasks({x.task_id for x in sel_tasks})
        act_q_rem = menu.addAction(
            f"移出等待队列 ({len(pending_q_items)})" if len(pending_q_items) > 1 else "移出等待队列",
            lambda _c=False, its=list(pending_q_items): self._remove_queue_items(its),
        )
        act_q_rem.setEnabled(bool(pending_q_items))

        menu.addSeparator()
        rem_lbl = f"从列表移除 ({n_sel})" if n_sel > 1 else "从列表移除"
        menu.addAction(rem_lbl, self._remove_selected_task)

        menu.exec(self.tbl.viewport().mapToGlobal(pos))

    def _on_row_selected(self):
        vis_rows = self._get_selected_visible_rows()
        if not vis_rows:
            self.current_task_id = None
            self._clear_task_details()
            return
        cur_row = self.tbl.currentRow()
        row = cur_row if cur_row in vis_rows else vis_rows[0]
        if 0 <= row < len(self.tasks):
            t = self.tasks[row]
            self.current_task_id = t.task_id
            self._show_task_details(t)

    @staticmethod
    def _file_stat_sig(path: str) -> Tuple[int, int]:
        if not path:
            return (0, 0)
        try:
            st = os.stat(path)
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (0, 0)

    def _tab_spec_key(
        self, items: Sequence[Tuple[ImageViewerWidget, str, int]]
    ) -> Tuple[Tuple[int, str, int, int, int], ...]:
        parts: List[Tuple[int, str, int, int, int]] = []
        for viewer, path, rot in items:
            mtime_ns, sz = self._file_stat_sig(path)
            parts.append((id(viewer), path or "", int(rot) % 360, mtime_ns, sz))
        return tuple(parts)

    def _load_tab_images(self, tab_idx: int, *, force: bool = False) -> None:
        items = self._pending_tab_images.get(tab_idx)
        if items is None:
            return
        spec_key = self._tab_spec_key(items)
        if not force and self._rendered_tab_specs.get(tab_idx) == spec_key:
            return
        self._rendered_tab_specs[tab_idx] = spec_key
        for viewer, path, rot in items:
            viewer.set_image_async(path, rot)

    def _flush_active_tab_preview(self) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self._load_tab_images(self.center_tabs.currentIndex())

    def _on_center_tab_changed(self, idx: int) -> None:
        if self._preview_debounce_timer.isActive():
            self._preview_debounce_timer.stop()
        self._load_tab_images(idx)

    def _clear_task_details(self):
        if hasattr(self, "_preview_debounce_timer") and self._preview_debounce_timer.isActive():
            self._preview_debounce_timer.stop()
        self._pending_tab_images.clear()
        self._rendered_tab_specs.clear()
        if hasattr(self, "btn_3d_back"):
            self._show_3d_back = False
            self.btn_3d_back.setEnabled(False)
            self.btn_3d_back.blockSignals(True)
            self.btn_3d_back.setChecked(False)
            self.btn_3d_back.blockSignals(False)
            self.btn_3d_front.blockSignals(True)
            self.btn_3d_front.setChecked(True)
            self.btn_3d_front.blockSignals(False)
        self.viewer_orig.clear()
        self.viewer_3d.clear()
        self.viewer_drw.clear()
        self.viewer_cmp_left.clear()
        self.viewer_cmp_right.clear()
        self.ed_spec_json.clear()
        self.ed_custom_script.clear()
        self.txt_qa_report.clear()
        if hasattr(self, "list_qa_issues"):
            self.list_qa_issues.clear()
        self.lbl_summary.setText("未选择任务")
        for chip in self.artifact_chips.values():
            chip.setEnabled(False)
        for btn in (self.btn_one_ai, self.btn_one_sw, self.btn_one_qa):
            btn.setEnabled(False)
        if hasattr(self, "btn_quick_group"):
            self.btn_quick_group.setEnabled(False)
        if hasattr(self, "btn_quick_tags"):
            self.btn_quick_tags.setEnabled(False)
        if hasattr(self, "btn_quick_qa_detail"):
            self.btn_quick_qa_detail.setEnabled(False)
        if hasattr(self, "lbl_rework_info"):
            self.lbl_rework_info.setText("未选择任务")
            if hasattr(self, "btn_qa_detail"):
                self.btn_qa_detail.setEnabled(False)
            if hasattr(self, "btn_patch_rework"):
                self.btn_patch_rework.setEnabled(False)
            if hasattr(self, "btn_rollback_patch"):
                self.btn_rollback_patch.setVisible(False)
                self.btn_rollback_patch.setEnabled(False)
            self.btn_rework_one.setEnabled(False)
            self.btn_mark_qa_pass.setEnabled(False)

    def _can_patch_task(self, t: TaskRecord) -> bool:
        if t.get_spec() is None or is_task_non_part(t):
            return False
        if self._is_task_active(t):
            return False
        issues = parse_task_qa_issues(t)
        ok, _reason = can_use_incremental_patch(t, issues, force_incremental=True)
        return ok

    def _can_rework_task(self, t: TaskRecord) -> bool:
        if t.get_spec() is None or is_task_non_part(t):
            return False
        if self._is_task_active(t):
            return False
        return (
            bool((t.qa_last_issues or "").strip())
            or bool((t.qa_summary or "").strip())
            or is_qa_failed(t.qa_status)
        )

    def _set_3d_preview_side(self, show_back: bool) -> None:
        self._show_3d_back = bool(show_back)
        if hasattr(self, "btn_3d_front"):
            self.btn_3d_front.blockSignals(True)
            self.btn_3d_front.setChecked(not self._show_3d_back)
            self.btn_3d_front.blockSignals(False)
        if hasattr(self, "btn_3d_back"):
            self.btn_3d_back.blockSignals(True)
            self.btn_3d_back.setChecked(self._show_3d_back)
            self.btn_3d_back.blockSignals(False)
        if self.current_task_id and self.current_task_id in self.task_map:
            t = self.task_map[self.current_task_id]
            target_path = (
                t.preview_3d_back_path
                if (self._show_3d_back and t.preview_3d_back_path)
                else t.preview_3d_path
            )
            tab1_items = [(self.viewer_3d, target_path, 0)]
            self._pending_tab_images[1] = tab1_items
            self._rendered_tab_specs.pop(1, None)
            if self.center_tabs.currentIndex() == 1:
                self._load_tab_images(1, force=True)

    def _show_task_details(self, t: TaskRecord):
        has_back = bool(t.preview_3d_back_path and os.path.isfile(t.preview_3d_back_path))
        if hasattr(self, "btn_3d_back"):
            self.btn_3d_back.setEnabled(has_back)
            if not has_back and self._show_3d_back:
                self._show_3d_back = False
                self.btn_3d_back.blockSignals(True)
                self.btn_3d_back.setChecked(False)
                self.btn_3d_back.blockSignals(False)
                self.btn_3d_front.blockSignals(True)
                self.btn_3d_front.setChecked(True)
                self.btn_3d_front.blockSignals(False)
        preview_3d_display = (
            t.preview_3d_back_path if (self._show_3d_back and has_back) else t.preview_3d_path
        )
        pending: Dict[int, List[Tuple[ImageViewerWidget, str, int]]] = {
            0: [(self.viewer_orig, t.image_path, t.rotation_deg)],
            1: [(self.viewer_3d, preview_3d_display, 0)],
            2: [(self.viewer_drw, t.preview_drw_path, 0)],
            3: [
                (self.viewer_cmp_left, t.image_path, t.rotation_deg),
                (self.viewer_cmp_right, t.preview_drw_path, 0),
            ],
        }
        self._pending_tab_images = pending
        cur_tab = self.center_tabs.currentIndex()
        cur_items = pending.get(cur_tab, [])
        cur_key = self._tab_spec_key(cur_items)
        if self._rendered_tab_specs.get(cur_tab) != cur_key:
            all_instant = all(
                (not p) or (not os.path.exists(p)) or ImageViewerWidget.is_preview_cached(p, r)
                for _v, p, r in cur_items
            )
            if all_instant:
                if self._preview_debounce_timer.isActive():
                    self._preview_debounce_timer.stop()
                self._load_tab_images(cur_tab)
            else:
                self._preview_debounce_timer.start()
        elif self._preview_debounce_timer.isActive():
            self._preview_debounce_timer.stop()

        if self.ed_spec_json.toPlainText() != t.spec_json:
            self.ed_spec_json.setPlainText(t.spec_json)
        if self.ed_custom_script.toPlainText() != t.custom_script:
            self.ed_custom_script.setPlainText(t.custom_script)
        qa_text = t.qa_summary or "尚未执行视觉质检复核。"
        if self.txt_qa_report.toPlainText() != qa_text:
            self.txt_qa_report.setPlainText(qa_text)
        self._refresh_qa_issues_ui(t)

        spec = t.get_spec()
        is_np = is_task_non_part(t)
        cat_txt = spec.category if spec else "未识别"
        conf_txt = f"{spec.confidence * 100:.0f}%" if spec else "-"
        wt_bp = f"{t.bom_weight_kg:g} kg" if t.bom_weight_kg is not None else "-"
        wt_3d = f"{t.calculated_mass_kg:.3f} kg" if t.calculated_mass_kg is not None else "-"
        diff = f"({t.mass_diff_pct:+.1f}%)" if t.mass_diff_pct is not None else ""
        src_tag = (t.source_kind or "image").upper()
        if t.dxf_path:
            src_tag += " (矢量DXF已提取)"
        eff_group = t.effective_group()
        group_html = f" &nbsp;|&nbsp; <b>分组：</b>{html.escape(eff_group)}" if eff_group else ""
        tags_html = (
            f" &nbsp;|&nbsp; <b>标记：</b>{html.escape(' '.join(f'#{tg}' for tg in t.tags))}"
            if t.tags
            else ""
        )
        if self._is_task_archived_in_package(t) and self._active_package is not None:
            rel_path = self._active_package.to_rel_path(t.source_path) or Path(t.source_path).name
            storage_html = f"<b>存储位置：</b>项目包内已归档 ({html.escape(rel_path)})"
        else:
            src_ref = t.source_path or t.image_path
            parent_dir = str(Path(src_ref).parent) if src_ref else "无外部原文件"
            storage_html = f"<b>存储位置：</b>外部原目录引用 ({html.escape(parent_dir)})"
        token_html = ""
        if t.ai_total_tokens > 0 or t.ai_call_count > 0:
            tok_total = (
                t.ai_total_tokens
                if t.ai_total_tokens > 0
                else (t.ai_input_tokens + t.ai_output_tokens + t.ai_thinking_tokens)
            )
            token_html = (
                f"<br><b>AI 消耗：</b>{format_token_count(tok_total)} Token "
                f"(入 {t.ai_input_tokens} / 出 {t.ai_output_tokens} / 思 {t.ai_thinking_tokens}) "
                f"| {t.ai_elapsed_sec:.1f}s | {html.escape(t.ai_model_used or '-')}"
            )
        self.lbl_summary.setText(
            f"<b>图号：</b>{html.escape(t.drawing_number or '-')} &nbsp;|&nbsp; <b>名称：</b>{html.escape(t.part_name or '-')} &nbsp;|&nbsp; <b>材料：</b>{html.escape(t.material or '-')}{group_html}{tags_html}<br>"
            f"<b>源文件：</b>{html.escape(src_tag)} &nbsp;|&nbsp; <b>建模类别：</b>{html.escape(cat_txt)} &nbsp;|&nbsp; <b>识图置信度：</b>{html.escape(conf_txt)}<br>"
            f"<b>重量核对：</b>蓝图 {html.escape(wt_bp)} vs 3D计算 {html.escape(wt_3d)} {html.escape(diff)}<br>"
            f"{storage_html}<br>"
            f"<b>备注：</b>{html.escape(t.notes or '无')}{token_html}"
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

        if hasattr(self, "btn_quick_group"):
            self.btn_quick_group.setEnabled(True)
        if hasattr(self, "btn_quick_tags"):
            self.btn_quick_tags.setEnabled(True)
        if hasattr(self, "btn_quick_qa_detail"):
            self.btn_quick_qa_detail.setEnabled(True)

        self.btn_one_ai.setEnabled(not is_np)
        self.btn_one_sw.setEnabled(not is_np)
        self.btn_one_qa.setEnabled(not is_np)
        if hasattr(self, "lbl_rework_info"):
            rw_cnt = int(t.qa_repair_round or 0)
            rw_fail_cnt = int(t.rework_fail_count or 0)
            if rw_fail_cnt > 0:
                self.lbl_rework_info.setText(
                    f"质检状态：{t.qa_status or '未质检'} | 本轮返工 {rw_cnt} | 累计返工未过 {rw_fail_cnt} 次"
                )
            else:
                self.lbl_rework_info.setText(
                    f"质检状态：{t.qa_status or '未质检'} | 已返工 {rw_cnt} 轮"
                )
            if hasattr(self, "btn_qa_detail"):
                self.btn_qa_detail.setEnabled(True)
            if hasattr(self, "btn_patch_rework"):
                self.btn_patch_rework.setEnabled(self._can_patch_task(t))
            if hasattr(self, "btn_rollback_patch"):
                has_bk = t.task_id in self._patch_backups
                self.btn_rollback_patch.setVisible(has_bk)
                self.btn_rollback_patch.setEnabled(has_bk)
            self.btn_rework_one.setEnabled(self._can_rework_task(t))
            self.btn_mark_qa_pass.setEnabled(
                (not is_np) and (bool(t.preview_drw_path) or is_qa_failed(t.qa_status))
            )

    def _save_task_sidecar_if_enabled(self, t: TaskRecord) -> None:
        if self.cfg.output_layout_mode != "sidecar" or self._active_package is not None:
            return
        src = (t.source_path or "").strip()
        if not src:
            return
        layout = resolve_companion_layout(src)
        ok, err = ensure_companion_dirs(layout)
        if not ok:
            norm_dir = os.path.normcase(os.path.abspath(str(Path(src).parent)))
            if norm_dir not in self._warned_readonly_folders:
                self._warned_readonly_folders.add(norm_dir)
                self.log(f"[伴生目录跳过] 无法创建 {layout.companion_dir}（可能为只读目录）：{err}")
            return
        img_src = (t.image_path or "").strip()
        if img_src and os.path.isfile(img_src):
            try:
                if os.path.normcase(os.path.abspath(img_src)) != os.path.normcase(
                    os.path.abspath(str(layout.preview_upright_png))
                ):
                    rot = int(t.rotation_deg or 0) % 360
                    if rot != 0:
                        from PIL import Image

                        with Image.open(img_src) as im:
                            im.rotate(-rot, expand=True).save(layout.preview_upright_png, format="PNG")
                    elif not layout.preview_upright_png.is_file():
                        shutil.copy2(img_src, layout.preview_upright_png)
            except Exception as exc:
                logger.debug("Upright preview copy skipped for %s: %s", src, exc)
        with self._save_state_commit_lock:
            ok_save, save_err = save_sidecar_json(t, layout=layout)
            if ok_save:
                with self._save_state_lock:
                    self._sidecar_write_versions[t.task_id] = (
                        self._sidecar_write_versions.get(t.task_id, 0) + 1
                    )
        if not ok_save:
            for msg in self._format_sidecar_skip_warnings([(src, save_err)]):
                self.log(msg)

    def _on_manual_rotation(self, new_deg: int):
        if self.current_task_id and self.current_task_id in self.task_map:
            t = self.task_map[self.current_task_id]
            t.rotation_deg = new_deg
            tab0_items = [(self.viewer_orig, t.image_path, new_deg)]
            tab3_items = [
                (self.viewer_cmp_left, t.image_path, new_deg),
                (self.viewer_cmp_right, t.preview_drw_path, 0),
            ]
            self._pending_tab_images[0] = tab0_items
            self._pending_tab_images[3] = tab3_items
            self._rendered_tab_specs[0] = self._tab_spec_key(tab0_items)
            self._rendered_tab_specs.pop(3, None)
            if self.center_tabs.currentIndex() == 3:
                self._load_tab_images(3, force=True)
            self._save_task_sidecar_if_enabled(t)
            self._save_state()

    def _refresh_token_stats(self):
        if not hasattr(self, "lbl_token_stats"):
            return
        counted = [t for t in self.tasks if t.ai_total_tokens > 0 or t.ai_call_count > 0]
        if not counted:
            self.lbl_token_stats.setText("Token: 0")
            self.lbl_token_stats.setToolTip("本批次累计 AI Token 消耗与耗时统计（暂无记录）")
            return
        total_tok = sum(
            t.ai_total_tokens
            if t.ai_total_tokens > 0
            else (t.ai_input_tokens + t.ai_output_tokens + t.ai_thinking_tokens)
            for t in counted
        )
        total_in = sum(t.ai_input_tokens for t in counted)
        total_out = sum(t.ai_output_tokens for t in counted)
        total_think = sum(t.ai_thinking_tokens for t in counted)
        total_cache = sum(t.ai_cache_read_tokens for t in counted)
        total_calls = sum(t.ai_call_count for t in counted)
        total_sec = sum(t.ai_elapsed_sec for t in counted)
        avg_tok = total_tok / len(counted)
        avg_sec = total_sec / len(counted)
        model_totals: Dict[str, Tuple[int, int]] = {}
        for t in counted:
            m = t.ai_model_used or "未知模型"
            tok = (
                t.ai_total_tokens
                if t.ai_total_tokens > 0
                else (t.ai_input_tokens + t.ai_output_tokens + t.ai_thinking_tokens)
            )
            prev_c, prev_t = model_totals.get(m, (0, 0))
            model_totals[m] = (prev_c + 1, prev_t + tok)
        model_lines = [
            f"  - {m}: {cnt} 张 / {format_token_count(tok)}"
            for m, (cnt, tok) in sorted(model_totals.items())
        ]
        self.lbl_token_stats.setText(f"Token: {format_token_count(total_tok)} ({len(counted)}张)")
        self.lbl_token_stats.setToolTip(
            f"已统计任务数：{len(counted)}（共 {total_calls} 次 AI 调用）\n"
            f"累计总 Token：{total_tok:,}（入 {total_in:,} / 出 {total_out:,} / 思 {total_think:,} / 缓存 {total_cache:,}）\n"
            f"单张平均：{format_token_count(avg_tok)} Token | 平均耗时 {avg_sec:.1f}s | 总耗时 {total_sec:.1f}s\n"
            + ("分模型统计：\n" + "\n".join(model_lines) if model_lines else "")
        )

    def _update_stats(self):
        total = len(self.tasks)
        ai_done = sum(
            1
            for t in self.tasks
            if "完成" in t.analyze_status or "已核对" in t.analyze_status or "已缓存" in t.analyze_status
        )
        sw_done = sum(1 for t in self.tasks if "完成" in t.sw_status)
        sw_skip = sum(1 for t in self.tasks if "跳过" in t.sw_status)
        qa_pass = sum(1 for t in self.tasks if is_qa_passed(t.qa_status))
        qa_fail = sum(1 for t in self.tasks if is_qa_failed(t.qa_status))
        sw_part = f"SW {sw_done} (跳过 {sw_skip})" if sw_skip else f"SW {sw_done}"
        qa_part = f"质检 {qa_pass} 通过 / {qa_fail} 未过" if qa_fail else f"质检 {qa_pass}"
        self.lbl_stats.setText(f"总计 {total} | 识图 {ai_done} | {sw_part} | {qa_part}")
        self._refresh_token_stats()
        self._refresh_selection_and_pipeline_counts()
        buildable = max(total - sw_skip, 0)
        if not self._running_jobs:
            if self.progress_bar.maximum() != 100:
                self.progress_bar.setRange(0, 100)
            self.progress_bar.setFormat(f"SW 总体完成进度: {sw_done}/{buildable} (%p%)")
            self.progress_bar.setValue(int(sw_done / buildable * 100) if buildable else 0)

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
        if is_non_part_spec(spec):
            t.analyze_status = "完成(非零件图)"
            t.notes = format_non_part_skip_reason(spec)
        else:
            t.analyze_status = "已核对" if val.ok else "待复核(警告)"
            t.notes = "；".join(val.warnings) if val.warnings else "参数校验通过"
        _sync_task_non_part_status(t, spec)
        t.previous_md5 = ""
        t.previous_spec_json = ""
        t.previous_custom_script = ""
        if t.file_md5:
            t.md5_state = "exact"
        self._refresh_task_row(t.task_id)
        self._save_task_sidecar_if_enabled(t)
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
    def _is_cli_engine_cancelled(self) -> bool:
        if self._project_cancel_event.is_set():
            return True
        if self.embedded_in_shell:
            return False
        return (
            (self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent.is_cancelled())
            or (self.cfg.ai_engine == "codex_cli" and CodexCLIAgent.is_cancelled())
        )

    def _check_engine_ready(self, *, interactive: bool = True) -> bool:
        if self.cfg.ai_engine == "antigravity_bridge":
            return True
        if self.cfg.ai_engine == "antigravity_cli":
            ok, msg = AntigravityCLIAgent(self.cfg).is_available()
            if not ok and interactive:
                QMessageBox.warning(self, "未检测到 Antigravity CLI (agy)", msg)
            return ok
        if self.cfg.ai_engine == "openai_api":
            try:
                self.cfg.resolve_openai_base_url()
            except ValueError as exc:
                if not interactive:
                    return False
                ans = QMessageBox.warning(
                    self,
                    "OpenAI Base URL 配置无效",
                    f"{exc}\n\n是否立即打开【设置】修正 OpenAI / GPT Base URL？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if ans == QMessageBox.StandardButton.Yes:
                    self._open_settings(tab_index=0)
                    try:
                        self.cfg.resolve_openai_base_url()
                    except ValueError:
                        return False
                    return bool(self.cfg.resolve_openai_api_key()) or self.cfg.is_local_openai_base_url()
                return False
            if bool(self.cfg.resolve_openai_api_key()) or self.cfg.is_local_openai_base_url():
                return True
            if not interactive:
                return False
            ans = QMessageBox.question(
                self,
                "缺少 OpenAI / GPT API Key",
                "当前引擎为【OpenAI / GPT 兼容 API】但尚未填写 Key（本地地址如 http://localhost:11434/v1 可免填）。\n"
                "点击【Yes】打开设置填写 API Key 或 Base URL。",
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._open_settings(tab_index=0)
            try:
                self.cfg.resolve_openai_base_url()
            except ValueError:
                return False
            return bool(self.cfg.resolve_openai_api_key()) or self.cfg.is_local_openai_base_url()
        if self.cfg.ai_engine == "codex_cli":
            ok = bool(CodexCLIAgent.resolve_codex_binary(self.cfg.codex_cli_path))
            if not ok and interactive:
                QMessageBox.warning(
                    self,
                    "未检测到 Codex CLI",
                    "未在本机找到 `codex` 可执行文件。\n"
                    "请先安装 OpenAI Codex CLI（`npm i -g @openai/codex`）并运行 `codex login` 登录 ChatGPT 订阅账号，"
                    "或在【设置】中指定 codex 路径。",
                )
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
        self._queues_cancelled = False
        self._quota_breaker_tripped = False
        self._quota_paused_banner = ""
        non_parts = [t for t in task_list if is_task_non_part(t)]
        if non_parts:
            for np_t in non_parts:
                self.log(f"[识图跳过] {np_t.drawing_number or np_t.task_id}: 非零件图，已跳过 AI 识图（右键可选择【恢复按零件处理】）。")
        valid = [
            t
            for t in task_list
            if (not is_task_non_part(t)) and t.image_path and os.path.exists(t.image_path)
        ]
        if not valid:
            if non_parts:
                return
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
            prev_upd = self.tbl.updatesEnabled()
            prev_blk = self.tbl.blockSignals(True)
            self.tbl.setUpdatesEnabled(False)
            try:
                for t in valid:
                    self._snapshot_task_if_recoverable(t)
                    t.qa_repair_round = 0
                    self._qa_repair_pending_build.discard(t.task_id)
                    self._active_rework_kinds.pop(t.task_id, None)
                    t.rework_awaiting_qa = False
                    t.rework_last_kind = ""
                    t.analyze_status = "等待AGY并发..."
                    r = row_by_id.get(t.task_id)
                    if r is not None:
                        self._populate_row(r, t, keep_checked=True)
            finally:
                self.tbl.blockSignals(prev_blk)
                self.tbl.setUpdatesEnabled(prev_upd)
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

        # Mode 2 & 3: Concurrent QThreadPool routed via ManagedRunQueue
        self._reset_project_cancel_for_new_run()
        batch_cancel = self._project_cancel_event
        if batch_cancel not in self._batch_cancel_events:
            self._batch_cancel_events.append(batch_cancel)
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
        prev_upd = self.tbl.updatesEnabled()
        prev_blk = self.tbl.blockSignals(True)
        self.tbl.setUpdatesEnabled(False)
        try:
            for t in valid:
                if self._run_queue.is_active("ai", t.task_id):
                    continue
                was_pending = self._run_queue.is_pending("ai", t.task_id)
                score, tier_lbl = self._estimate_task_complexity_and_tier(t, "analyze")
                added = self._run_queue.enqueue(
                    "ai",
                    t.task_id,
                    {
                        "cancel_event": batch_cancel,
                        "repair_feedback": "",
                        "force_auto_build": False,
                        "previous_spec_json": "",
                        "previous_script": "",
                    },
                    priority=10,
                    drawing_number=t.drawing_number,
                    part_name=t.part_name,
                    source_group=t.source_group,
                    complexity_score=score,
                    tier_label=tier_lbl,
                    detail="常规",
                )
                if not added:
                    continue
                self._snapshot_task_if_recoverable(t)
                t.qa_repair_round = 0
                self._qa_repair_pending_build.discard(t.task_id)
                self._active_rework_kinds.pop(t.task_id, None)
                t.rework_awaiting_qa = False
                t.rework_last_kind = ""
                t.analyze_status = "排队中"
                r = row_by_id.get(t.task_id)
                if r is not None:
                    self._populate_row(r, t, keep_checked=True)
        finally:
            self.tbl.blockSignals(prev_blk)
            self.tbl.setUpdatesEnabled(prev_upd)
        self._drain_run_queue()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._update_stats()
        self._refresh_stop_button_state()
        self._refresh_quote_sync_bar()
        self._schedule_save_state()
        if self._run_queue.is_paused():
            self.log(f"队列当前已暂停，已将 {len(valid)} 项识图任务加入等待队列（恢复队列后自动派发）。")
        else:
            self.log(f"已派发 {len(valid)} 项并发识图任务（引擎={AI_ENGINES.get(self.cfg.ai_engine)}，并发={self.cfg.max_gemini_workers}）。")

    def _run_batch_analyze(self):
        checked = self._get_checked_tasks()
        valid = [
            t
            for t in checked
            if (not is_task_non_part(t)) and t.image_path and os.path.exists(t.image_path)
        ]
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

    def _is_runnable_live(self, runnable: Any) -> bool:
        if self._closing or not shiboken6.isValid(self):
            return False
        if id(runnable) not in self._live_runnable_ids:
            return False
        is_cancelled = getattr(runnable, "_is_cancelled", None)
        if callable(is_cancelled) and is_cancelled():
            return False
        return True

    def _release_runnable(
        self,
        runnable,
        fallback_key: Optional[Tuple[str, str]] = None,
        *,
        tick: bool = True,
    ):
        self._live_runnable_ids.discard(id(runnable))
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)
        owned_q_key = self._runnable_queue_keys.pop(id(runnable), None)
        q_key = owned_q_key or fallback_key
        if q_key is None:
            try:
                q_key = getattr(runnable, "_bp2sw_queue_key", None)
            except RuntimeError:
                q_key = None
        if owned_q_key is not None:
            self._run_queue.mark_finished(owned_q_key[0], owned_q_key[1])
        if q_key is not None:
            still_owned = any(
                id(r) in self._live_runnable_ids and self._runnable_queue_keys.get(id(r)) == q_key
                for r in self._active_runnables
            )
            if not still_owned and q_key in self._running_jobs:
                self._clear_job_running(q_key[0], q_key[1], tick=False)
                if tick:
                    self._tick_running_progress()
        self._drain_run_queue()
        self._refresh_queue_ui()

    def _drain_run_queue(self) -> int:
        if self._closing or not shiboken6.isValid(self):
            return 0
        max_workers = max(1, int(self.cfg.max_gemini_workers))
        self.thread_pool.setMaxThreadCount(max_workers)
        launched = self._run_queue.pop_ready(max_workers)
        if not launched:
            return 0
        row_by_id = {t.task_id: r for r, t in enumerate(self.tasks)}
        started_count = 0
        for kind, tid, payload in launched:
            t = self.task_map.get(tid)
            if t is None:
                self._run_queue.mark_finished(kind, tid)
                continue
            p_dict = payload if isinstance(payload, dict) else {}
            cancel_ev = p_dict.get("cancel_event") or self._project_cancel_event
            if kind == "ai":
                bom_hint = self.bom_data.get(normalize_drawing_no(t.drawing_number))
                prev_spec_obj: Optional[BlueprintSpec] = p_dict.get("previous_spec")
                runnable = GeminiAnalyzeRunnable(
                    dataclasses.replace(self.cfg),
                    t.model_copy(deep=True),
                    bom_hint=bom_hint,
                    cancel_event=cancel_ev,
                    repair_feedback=str(p_dict.get("repair_feedback") or ""),
                    previous_spec=prev_spec_obj,
                    previous_script=str(p_dict.get("previous_script") or ""),
                    force_auto_build=bool(p_dict.get("force_auto_build", False)),
                    ignore_global_cancel=True,
                )
                runnable._bp2sw_queue_key = (kind, tid)
                self._live_runnable_ids.add(id(runnable))
                runnable.signals.started.connect(
                    lambda _tid, _r=runnable: self._on_ai_started(_tid) if self._is_runnable_live(_r) else None
                )
                runnable.signals.progress.connect(
                    lambda _tid, msg, _r=runnable: self._on_ai_progress(_tid, msg) if self._is_runnable_live(_r) else None
                )
                runnable.signals.spec_ready.connect(
                    lambda _tid, sj, rot, val, _r=runnable: self._on_ai_spec_ready(_tid, sj, rot, val) if self._is_runnable_live(_r) else None
                )
                runnable.signals.finished.connect(
                    lambda _tid, sj, rot, val, scr, _r=runnable: self._handle_ai_finished(_r, _tid, sj, rot, val, scr)
                )
                runnable.signals.failed.connect(
                    lambda _tid, err, _r=runnable: self._handle_ai_failed(_r, _tid, err)
                )
                runnable.signals.settled.connect(
                    lambda _r=runnable, _k=(kind, tid): self._release_runnable(_r, fallback_key=_k)
                )
            else:
                self._remember_prior_qa_status(t)
                t.qa_status = "质检中..."
                r_idx = row_by_id.get(t.task_id)
                if r_idx is not None:
                    self._populate_row(r_idx, t, keep_checked=True)
                self._set_job_running("qa", t.task_id, "AI视觉对比质检中...", reset_start=True)
                runnable = GeminiQARunnable(
                    dataclasses.replace(self.cfg),
                    t.model_copy(deep=True),
                    cancel_event=cancel_ev,
                    ignore_global_cancel=True,
                )
                runnable._bp2sw_queue_key = (kind, tid)
                self._live_runnable_ids.add(id(runnable))
                runnable.signals.progress.connect(
                    lambda _tid, msg, _r=runnable: self._set_job_running("qa", _tid, msg) if self._is_runnable_live(_r) else None
                )
                runnable.signals.finished.connect(lambda _tid, rep, _r=runnable: self._handle_qa_finished(_r, _tid, rep))
                runnable.signals.failed.connect(lambda _tid, err, _r=runnable: self._handle_qa_failed(_r, _tid, err))
                runnable.signals.settled.connect(
                    lambda _r=runnable, _k=(kind, tid): self._release_runnable(_r, fallback_key=_k)
                )

            runnable.setAutoDelete(False)
            self._active_runnables.append(runnable)
            self._runnable_queue_keys[id(runnable)] = (kind, tid)
            self.thread_pool.start(runnable)
            started_count += 1
        return started_count

    def _record_runnable_usage(self, runnable, tid: str) -> None:
        usage = getattr(runnable, "last_usage", None)
        if not isinstance(usage, TokenUsageStats) or not usage.has_usage():
            return
        t = self.task_map.get(tid)
        if t is None:
            return
        t.record_usage(usage)
        self._refresh_token_stats()

    def _handle_ai_finished(self, runnable, tid: str, spec_json: str, applied_rot: int, val: ValidationResult, custom_script: str):
        was_live = self._is_runnable_live(runnable)
        self._release_runnable(runnable, tick=False)
        if self._closing or not shiboken6.isValid(self):
            return
        self._record_runnable_usage(runnable, tid)
        if not was_live:
            self._tick_running_progress()
            return
        self._on_ai_finished(
            tid,
            spec_json,
            applied_rot,
            val,
            custom_script,
            force_auto_build=bool(getattr(runnable, "force_auto_build", False)),
        )
        self._tick_running_progress()

    def _handle_ai_failed(self, runnable, tid: str, err: str):
        was_live = self._is_runnable_live(runnable)
        self._release_runnable(runnable, tick=False)
        if self._closing or not shiboken6.isValid(self):
            return
        self._record_runnable_usage(runnable, tid)
        if not was_live:
            self._schedule_save_state()
            self._tick_running_progress()
            return
        self._on_ai_failed(
            tid,
            err,
            is_qa_repair=bool(getattr(runnable, "force_auto_build", False)),
        )
        self._tick_running_progress()

    def _on_ai_started(self, tid: str):
        if self._closing or not shiboken6.isValid(self):
            return
        if tid in self.task_map:
            t = self.task_map[tid]
            t.analyze_status = "识图中..."
            self._refresh_task_row(tid, persist=False)
            self._schedule_save_state()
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
        "md5_state",
        "previous_md5",
        "previous_spec_json",
        "previous_custom_script",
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
        if not any(k in task.analyze_status for k in ("完成", "已核对", "已缓存", "MD5变化")):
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
        t.drawing_number = resolve_best_drawing_no(
            spec.drawing_number,
            t.drawing_number,
            t.source_path,
            t.image_path,
        )
        t.part_name = spec.part_name or t.part_name
        t.material = spec.material or t.material
        if spec.blueprint_weight_kg is not None:
            t.bom_weight_kg = spec.blueprint_weight_kg
        t.calculated_mass_kg = val.estimated_mass_kg
        t.mass_diff_pct = val.mass_diff_pct
        t.analyze_status = "生成脚本中..."
        t.notes = f"尺寸已识别({spec.category})，正在生成 SolidWorks 异形件脚本..."
        self._refresh_task_row(tid, persist=False)
        self._schedule_save_state()
        self._set_job_running("ai", tid, "生成异形件SW脚本中...", reset_start=False)
        self.log(f"[{t.drawing_number}] 蓝图尺寸识别完成 ({t.part_name}, {t.material})，正在自动生成异形件 SW 建模脚本...")

    def _on_ai_finished(
        self,
        tid: str,
        spec_json: str,
        applied_rot: int,
        val: ValidationResult,
        custom_script: str,
        *,
        force_auto_build: Optional[bool] = None,
    ):
        if self._closing or not shiboken6.isValid(self):
            return
        self._run_queue.mark_finished("ai", tid)
        if force_auto_build is None:
            is_qa_repair = tid in self._qa_repair_pending_build
            self._qa_repair_pending_build.discard(tid)
        else:
            is_qa_repair = bool(force_auto_build)
            if is_qa_repair:
                self._qa_repair_pending_build.discard(tid)
        t = self.task_map.get(tid)
        if not t:
            return
        if is_qa_repair or tid not in self._qa_repair_pending_build:
            self._pending_reanalyze_snapshots.pop(tid, None)
        spec = BlueprintSpec.model_validate_json(spec_json)
        t.spec_json = spec_json
        t.rotation_deg = applied_rot
        t.drawing_number = resolve_best_drawing_no(
            spec.drawing_number,
            t.drawing_number,
            t.source_path,
            t.image_path,
        )
        t.part_name = spec.part_name or t.part_name
        t.material = spec.material or t.material
        if spec.blueprint_weight_kg is not None:
            t.bom_weight_kg = spec.blueprint_weight_kg
        if custom_script:
            t.custom_script = custom_script
        elif is_qa_repair and spec.category != "custom_script":
            t.custom_script = ""
        t.calculated_mass_kg = val.estimated_mass_kg
        t.mass_diff_pct = val.mass_diff_pct
        status, notes, val = _classify_analyzed_spec(spec, val=val)
        t.analyze_status = status
        t.notes = notes
        is_np = _sync_task_non_part_status(t, spec)
        if is_np:
            t.rework_pending = False
        elif is_qa_repair and (spec.category != "custom_script" or bool((custom_script or "").strip())):
            t.rework_pending = False
        t.previous_md5 = ""
        t.previous_spec_json = ""
        t.previous_custom_script = ""
        if t.file_md5:
            t.md5_state = "exact"
        self._refresh_task_row(tid)
        self._record_batch_progress("ok")
        self._save_task_sidecar_if_enabled(t)
        if is_np:
            self.log(f"[识图完成] {t.drawing_number} {t.part_name} -> 非零件图，已跳过 3D 建模（{notes}）")
        else:
            self.log(f"[识图完成] {t.drawing_number} {t.part_name} | 类别={spec.category} | 理论重={val.estimated_mass_kg}kg")

        if not is_qa_repair:
            self._active_rework_kinds.pop(tid, None)
            t.rework_awaiting_qa = False
            t.rework_last_kind = ""
        if (
            (is_qa_repair or self.cfg.auto_build_sw_after_analyze)
            and not is_np
            and not self._queues_cancelled
            and not self._quota_breaker_tripped
        ):
            if is_qa_repair:
                self._dispatch_sw([t], preserve_rework_kind=True)
            else:
                self._dispatch_sw([t])
        elif is_qa_repair:
            self._active_rework_kinds.pop(tid, None)

    def _on_ai_failed(self, tid: str, err: str, *, is_qa_repair: Optional[bool] = None):
        if self._closing or not shiboken6.isValid(self):
            return
        self._run_queue.mark_finished("ai", tid)
        if is_qa_repair is None:
            was_qa_repair = tid in self._qa_repair_pending_build
            self._qa_repair_pending_build.discard(tid)
        else:
            was_qa_repair = bool(is_qa_repair)
            if was_qa_repair:
                self._qa_repair_pending_build.discard(tid)
        t = self.task_map.get(tid)
        if not t:
            return
        if was_qa_repair or (is_qa_repair is None and "自愈纠错" in t.qa_status):
            t.rework_pending = False
            t.qa_status = f"未通过({t.qa_score})" if t.qa_score is not None else "未质检"
        if is_quota_exhausted_error(err):
            self._active_rework_kinds.pop(tid, None)
            rolled_back = self._rollback_reanalyze_snapshot(t)
            if rolled_back or _restore_prior_complete_status_if_valid(t):
                self._refresh_task_row(tid)
                self.log(f"[配额上限] {t.drawing_number} 配额不足，已保留既有识图结果")
            else:
                t.analyze_status = "失败"
                t.notes = err.splitlines()[0][:160]
                self._refresh_task_row(tid)
                self.log(f"[识图失败] {t.drawing_number}: {err}")
            self._handle_quota_exhausted("蓝图识图", t, err)
            return
        if was_qa_repair:
            self._active_rework_kinds.pop(tid, None)
            t.rework_pending = False
            rolled_back = self._rollback_reanalyze_snapshot(t)
            if not rolled_back and not _restore_prior_complete_status_if_valid(t):
                t.analyze_status = "失败"
                t.notes = err.splitlines()[0][:160]
            rw_fail_cnt = record_task_rework_failure(
                t,
                kind="full_rework",
                qa_score=t.qa_score,
                qa_3d_score=t.qa_3d_score,
                qa_2d_score=t.qa_2d_score,
                model=t.ai_model_used,
                summary=f"返工识图失败: {err[:140]}",
            )
            self._refresh_task_row(tid)
            self._save_task_sidecar_if_enabled(t)
            self._record_batch_progress("fail")
            self.log(f"[返工仍未通过 #{rw_fail_cnt}] {t.drawing_number}: 返工识图失败")
            self.log(f"[视觉质检自动纠错失败] {t.drawing_number}: {err}（已保留纠错前的有效规格与脚本）")
            return
        if tid not in self._qa_repair_pending_build:
            self._pending_reanalyze_snapshots.pop(tid, None)
        t.analyze_status = "失败"
        t.notes = err.splitlines()[0][:160]
        self._refresh_task_row(tid)
        self._record_batch_progress("fail")
        self.log(f"[识图失败] {t.drawing_number}: {err}")

    # ---- Visual QA ----
    @staticmethod
    def _is_task_qa_ready(t: TaskRecord) -> bool:
        """Return True when a part task has both source blueprint and generated drawing preview."""
        return (
            (not is_task_non_part(t))
            and bool(t.preview_drw_path and os.path.exists(t.preview_drw_path))
            and bool(t.image_path and os.path.exists(t.image_path))
        )

    def _active_sw_task_ids(self) -> Set[str]:
        if callable(getattr(self.sw_worker, "active_build_task_ids", None)):
            return set(self.sw_worker.active_build_task_ids())
        return set()

    def _queued_and_active_sw_task_ids(self) -> Set[str]:
        ids = self._active_sw_task_ids()
        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)):
            try:
                for row in self.sw_worker.list_queue_snapshot():
                    state = str(row.get("state") or "")
                    if state in ("running", "queued"):
                        tid = str(row.get("task_id") or "")
                        if tid:
                            ids.add(tid)
            except Exception as exc:
                logger.debug("Failed reading SW queue snapshot for rework busy check: %s", exc)
        return ids

    def _is_task_busy_for_rework(self, t: TaskRecord, busy_sw_ids: Optional[Set[str]] = None) -> bool:
        """Return True when a task is actively running, queued, or pending rebuild/rework."""
        sw_ids = self._queued_and_active_sw_task_ids() if busy_sw_ids is None else busy_sw_ids
        return (
            self._is_task_active(t)
            or (t.task_id in self._active_rework_kinds)
            or (t.task_id in self._qa_repair_pending_build)
            or (t.task_id in sw_ids)
            or self._run_queue.is_active("ai", t.task_id)
            or self._run_queue.is_pending("ai", t.task_id)
            or self._run_queue.is_active("qa", t.task_id)
            or self._run_queue.is_pending("qa", t.task_id)
        )

    def _stubborn_escalation_note(self, tasks: Sequence[TaskRecord]) -> str:
        if not bool(getattr(self.cfg, "auto_escalate_stubborn_rework", True)):
            return ""
        n_stubborn = sum(
            1
            for t in tasks
            if max(0, int(t.rework_fail_count or 0)) >= 1
            or max(0, int(t.qa_repair_round or 0)) >= 2
        )
        if n_stubborn <= 0:
            return ""
        return f"\n（其中 {n_stubborn} 项顽固件将自动单件升档至高配模型，其余零件保持原配置）"

    def _collect_patch_rework_buckets(
        self, mode: str = "qa_failed"
    ) -> Tuple[List[TaskRecord], List[TaskRecord], List[TaskRecord]]:
        """Collect incremental patch rework tasks as (patch_ready, fallback_only, busy)."""
        busy_sw_ids = self._queued_and_active_sw_task_ids()
        if mode == "qa_failed":
            pool = [
                t
                for t in self.tasks
                if t.get_spec() is not None
                and not is_task_non_part(t)
                and is_qa_failed(t.qa_status)
            ]
        else:
            pool = [
                t
                for t in self._get_checked_tasks()
                if t.get_spec() is not None and not is_task_non_part(t)
            ]
        patch_ready: List[TaskRecord] = []
        fallback_only: List[TaskRecord] = []
        busy: List[TaskRecord] = []
        for t in pool:
            if self._is_task_busy_for_rework(t, busy_sw_ids):
                busy.append(t)
            else:
                can_patch = can_use_incremental_patch(
                    t, parse_task_qa_issues(t), force_incremental=True
                )[0]
                prefer_full, _pf_reason = should_prefer_full_rework_over_patch(t)
                if can_patch and not prefer_full:
                    patch_ready.append(t)
                elif mode == "qa_failed" or is_qa_failed(t.qa_status):
                    fallback_only.append(t)
        return patch_ready, fallback_only, busy

    def _collect_full_rework_buckets(
        self, mode: str = "qa_failed"
    ) -> Tuple[List[TaskRecord], List[TaskRecord], List[TaskRecord]]:
        """Collect full rework tasks as (qa_failed_ready, other_ready, busy)."""
        busy_sw_ids = self._queued_and_active_sw_task_ids()
        if mode == "qa_failed":
            pool = [
                t
                for t in self.tasks
                if t.get_spec() is not None
                and not is_task_non_part(t)
                and is_qa_failed(t.qa_status)
            ]
        else:
            pool = [
                t
                for t in self._get_checked_tasks()
                if t.get_spec() is not None and not is_task_non_part(t)
            ]
        qa_failed_ready: List[TaskRecord] = []
        other_ready: List[TaskRecord] = []
        busy: List[TaskRecord] = []
        for t in pool:
            if self._is_task_busy_for_rework(t, busy_sw_ids):
                busy.append(t)
            elif is_qa_failed(t.qa_status):
                qa_failed_ready.append(t)
            else:
                other_ready.append(t)
        return qa_failed_ready, other_ready, busy

    def _refresh_redrw_batch_menu_counts(self) -> None:
        patch_failed, _fb_f, _busy_pf = self._collect_patch_rework_buckets("qa_failed")
        patch_checked, _fb_c, _busy_pc = self._collect_patch_rework_buckets("checked")
        full_failed, _other_f, _busy_ff = self._collect_full_rework_buckets("qa_failed")
        full_c_failed, full_c_other, _busy_fc = self._collect_full_rework_buckets("checked")
        if hasattr(self, "act_redrw_patch_qa_failed"):
            self.act_redrw_patch_qa_failed.setText(f"局部返工：质检未通过零件 ({len(patch_failed)})")
        if hasattr(self, "act_redrw_patch_checked"):
            self.act_redrw_patch_checked.setText(f"局部返工：已勾选可补修零件 ({len(patch_checked)})")
        if hasattr(self, "act_redrw_full_qa_failed"):
            self.act_redrw_full_qa_failed.setText(f"全局返工：质检未通过零件 ({len(full_failed)})")
        if hasattr(self, "act_redrw_full_checked"):
            self.act_redrw_full_checked.setText(
                f"全局返工：已勾选任务 ({len(full_c_failed) + len(full_c_other)})"
            )

    def _run_batch_patch_rework(self, mode: str = "qa_failed") -> None:
        if self.cfg.ai_engine == "antigravity_bridge":
            QMessageBox.information(
                self,
                "提示",
                "当前为【Antigravity 桥接协作】模式，请先切换为【Antigravity 自动并发】、【Gemini API】、【OpenAI / GPT 兼容 API】或【Codex CLI】以执行局部增量补修。",
            )
            return
        patch_ready, fallback_only, busy = self._collect_patch_rework_buckets(mode)
        busy_note = f"\n（另有 {len(busy)} 项正在执行或排队中，已自动跳过）" if busy else ""
        if not patch_ready:
            if fallback_only:
                scope_prefix = "已勾选的" if mode == "checked" else "当前"
                n_prefer_full = sum(
                    1 for t in fallback_only if should_prefer_full_rework_over_patch(t)[0]
                )
                n_missing_base = len(fallback_only) - n_prefer_full
                reason_parts: List[str] = []
                if n_prefer_full:
                    reason_parts.append(f"{n_prefer_full} 项因 3D 评分过低或局部补修累计失败过多")
                if n_missing_base:
                    reason_parts.append(
                        f"{n_missing_base} 项缺少现有 SolidWorks 脚本且非带已有 .SLDPRT 的纯 2D 漏标"
                    )
                reason_note = (
                    "；".join(reason_parts)
                    or "3D 评分过低、局部补修多次失败，或缺少现有脚本/纯 2D 条件，不建议继续局部补修"
                )
                ans = QMessageBox.question(
                    self,
                    "局部返工不可用",
                    f"{scope_prefix} {len(fallback_only)} 项质检未通过零件不适合局部增量补修（{reason_note}）。"
                    f"是否改用【全局返工】重建这 {len(fallback_only)} 项？"
                    f"{busy_note}{self._stubborn_escalation_note(fallback_only)}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans == QMessageBox.StandardButton.Yes:
                    self._rework_tasks(fallback_only)
                return
            if busy:
                QMessageBox.information(
                    self,
                    "提示",
                    f"符合条件的 {len(busy)} 项零件当前正在执行或排队中，请等待完成。",
                )
                return
            QMessageBox.information(
                self,
                "提示",
                "当前没有满足局部返工条件的零件（需已有规格 JSON、非零件图跳过，且具备现有 SolidWorks 脚本，或存在可定位的纯 2D 漏标缺陷及已有 .SLDPRT）。",
            )
            return
        if patch_ready and fallback_only:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("局部返工确认")
            if mode == "checked":
                lead_text = (
                    f"已勾选 {len(patch_ready) + len(fallback_only)} 项可处理零件，"
                    f"其中 {len(patch_ready)} 项可局部增量补修，{len(fallback_only)} 项质检未通过但需回退全量返工。"
                )
            else:
                lead_text = (
                    f"共发现 {len(patch_ready) + len(fallback_only)} 项质检未通过零件，"
                    f"其中 {len(patch_ready)} 项可局部增量补修，{len(fallback_only)} 项需回退全量返工。"
                )
            box.setText(
                f"{lead_text}{busy_note}{self._stubborn_escalation_note(patch_ready + fallback_only)}"
            )
            btn_patch_only = box.addButton(
                f"仅局部返工可补修项 ({len(patch_ready)})",
                QMessageBox.ButtonRole.AcceptRole,
            )
            btn_all = box.addButton(
                f"全部返工（含 {len(fallback_only)} 项回退全量）",
                QMessageBox.ButtonRole.DestructiveRole,
            )
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_patch_only)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_patch_only:
                self._patch_rework_tasks(patch_ready, force_incremental=True)
            elif clicked == btn_all:
                if not self._check_engine_ready(interactive=True):
                    return
                if not self._ensure_sw_mode_ready_for_build():
                    return
                if patch_ready:
                    self._patch_rework_tasks(patch_ready, force_incremental=True)
                if fallback_only:
                    self._rework_tasks(fallback_only)
            return
        if len(patch_ready) > 1:
            ans = QMessageBox.question(
                self,
                "局部返工确认",
                f"确定对 {len(patch_ready)} 项零件执行局部增量补修吗？"
                f"{busy_note}{self._stubborn_escalation_note(patch_ready)}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._patch_rework_tasks(patch_ready, force_incremental=True)

    def _run_batch_full_rework(self, mode: str = "qa_failed") -> None:
        if self.cfg.ai_engine == "antigravity_bridge":
            QMessageBox.information(
                self,
                "提示",
                "当前为【Antigravity 桥接协作】模式，请先切换为【Antigravity 自动并发】、【Gemini API】、【OpenAI / GPT 兼容 API】或【Codex CLI】以执行自动返工修正。",
            )
            return
        qa_failed_ready, other_ready, busy = self._collect_full_rework_buckets(mode)
        busy_note = f"\n（另有 {len(busy)} 项正在执行或排队中，已自动跳过）" if busy else ""
        if mode == "qa_failed":
            if not qa_failed_ready:
                if busy:
                    QMessageBox.information(
                        self,
                        "提示",
                        f"质检未通过的 {len(busy)} 项零件当前正在执行或排队中，请等待完成。",
                    )
                else:
                    QMessageBox.information(self, "提示", "当前没有质检未通过的可返工零件。")
                return
            if len(qa_failed_ready) > 1:
                ans = QMessageBox.question(
                    self,
                    "全局返工确认",
                    f"确定对 {len(qa_failed_ready)} 项质检未通过零件执行全局返工重建吗？"
                    f"{busy_note}{self._stubborn_escalation_note(qa_failed_ready)}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
            self._rework_tasks(qa_failed_ready)
            return

        all_ready = qa_failed_ready + other_ready
        if not all_ready:
            if busy:
                QMessageBox.information(
                    self,
                    "提示",
                    f"已勾选的 {len(busy)} 项可返工零件当前正在执行或排队中，请等待完成。",
                )
            else:
                QMessageBox.information(
                    self,
                    "提示",
                    "已勾选中没有可执行全局返工的零件（需已有规格 JSON 且跳过非零件图）。",
                )
            return
        if qa_failed_ready and other_ready:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("全局返工确认")
            box.setText(
                f"已勾选 {len(all_ready)} 项可返工零件，其中 {len(qa_failed_ready)} 项质检未通过，"
                f"{len(other_ready)} 项为已通过或未质检状态。"
                f"{busy_note}{self._stubborn_escalation_note(all_ready)}"
            )
            btn_failed = box.addButton(
                f"仅全局返工质检未通过项 ({len(qa_failed_ready)})",
                QMessageBox.ButtonRole.AcceptRole,
            )
            btn_all = box.addButton(
                f"全部全局返工 ({len(all_ready)})",
                QMessageBox.ButtonRole.DestructiveRole,
            )
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_failed)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_failed:
                self._rework_tasks(qa_failed_ready)
            elif clicked == btn_all:
                self._rework_tasks(all_ready)
            return
        if other_ready and not qa_failed_ready:
            ans = QMessageBox.question(
                self,
                "全局返工确认",
                f"已勾选的 {len(other_ready)} 项零件均非【质检未通过】状态，确定全部执行全局返工重建吗？"
                f"{busy_note}{self._stubborn_escalation_note(other_ready)}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._rework_tasks(other_ready)
            return
        if len(qa_failed_ready) > 1:
            ans = QMessageBox.question(
                self,
                "全局返工确认",
                f"确定对 {len(qa_failed_ready)} 项质检未通过零件执行全局返工重建吗？"
                f"{busy_note}{self._stubborn_escalation_note(qa_failed_ready)}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._rework_tasks(qa_failed_ready)

    def _is_task_busy_for_qa(self, t: TaskRecord, active_sw_ids: Optional[Set[str]] = None) -> bool:
        """Return True when a task is actively running, queued, or mid-rework so its preview may be stale."""
        sw_ids = self._active_sw_task_ids() if active_sw_ids is None else active_sw_ids
        return (
            self._is_task_active(t)
            or (t.task_id in self._active_rework_kinds)
            or (t.task_id in sw_ids)
            or self._run_queue.is_active("qa", t.task_id)
            or self._run_queue.is_pending("qa", t.task_id)
        )

    def _partition_qa_buckets(
        self,
        tasks: Sequence[TaskRecord],
        active_sw_ids: Set[str],
    ) -> Tuple[List[TaskRecord], List[TaskRecord], List[TaskRecord]]:
        ready: List[TaskRecord] = []
        missing: List[TaskRecord] = []
        busy: List[TaskRecord] = []
        for t in tasks:
            if self._is_task_busy_for_qa(t, active_sw_ids):
                busy.append(t)
            elif self._is_task_qa_ready(t):
                ready.append(t)
            else:
                missing.append(t)
        return ready, missing, busy

    def _collect_rework_qa_buckets(
        self, mode: str = "auto"
    ) -> Tuple[List[TaskRecord], List[TaskRecord], List[TaskRecord]]:
        """Collect rework-only QA tasks from self.tasks as (ready, missing_preview, busy)."""
        active_sw_ids = self._active_sw_task_ids()
        awaiting = [t for t in self.tasks if is_task_rework_awaiting_qa(t)]
        awaiting_ready, awaiting_missing, awaiting_busy = self._partition_qa_buckets(awaiting, active_sw_ids)
        if mode == "awaiting":
            return awaiting_ready, awaiting_missing, awaiting_busy

        reworked = [t for t in self.tasks if is_task_reworked_unpassed(t)]
        reworked_ready, reworked_missing, reworked_busy = self._partition_qa_buckets(reworked, active_sw_ids)
        if mode == "all_reworked_unpassed":
            return reworked_ready, reworked_missing, reworked_busy

        if awaiting_ready:
            return awaiting_ready, awaiting_missing, awaiting_busy
        if reworked_ready:
            return reworked_ready, reworked_missing, reworked_busy
        missing_seen = {t.task_id for t in awaiting_missing}
        busy_seen = {t.task_id for t in awaiting_busy}
        return (
            [],
            awaiting_missing + [t for t in reworked_missing if t.task_id not in missing_seen],
            awaiting_busy + [t for t in reworked_busy if t.task_id not in busy_seen],
        )

    def _collect_rework_qa_candidates(self, mode: str = "auto") -> Tuple[List[TaskRecord], List[TaskRecord]]:
        """Collect rework-only QA candidate tasks from self.tasks as (ready, missing_preview)."""
        ready, missing_preview, _busy = self._collect_rework_qa_buckets(mode)
        return ready, missing_preview

    def _refresh_qa_batch_menu_counts(self) -> None:
        awaiting_ready, _missing, _busy = self._collect_rework_qa_buckets("awaiting")
        reworked_ready, _missing2, _busy2 = self._collect_rework_qa_buckets("all_reworked_unpassed")
        if hasattr(self, "act_qa_rework_awaiting"):
            self.act_qa_rework_awaiting.setText(f"仅复检返工待复检零件 ({len(awaiting_ready)})")
        if hasattr(self, "act_qa_rework_all"):
            self.act_qa_rework_all.setText(f"复检全部未通过的返工零件 ({len(reworked_ready)})")

    def _run_rework_only_qa(self, mode: str = "auto") -> None:
        ready, missing_preview, busy = self._collect_rework_qa_buckets(mode)
        if ready:
            skip_parts: List[str] = []
            if busy:
                skip_parts.append(f"{len(busy)} 项正在执行或排队中")
            if missing_preview:
                skip_parts.append(f"{len(missing_preview)} 项尚未生成工程图预览")
            skip_note = f"（另跳过{'、'.join(skip_parts)}）" if skip_parts else ""
            self.log(f"[返工专项复检] 正在仅对 {len(ready)} 项返工零件执行视觉质检...{skip_note}")
            self._dispatch_qa(ready, interactive=True)
            return
        if busy and missing_preview:
            QMessageBox.information(
                self,
                "提示",
                f"{len(busy)} 项返工零件正在执行或排队中，另有 {len(missing_preview)} 项尚未生成工程图预览，请先等待完成。",
            )
            return
        if busy:
            QMessageBox.information(
                self,
                "提示",
                f"{len(busy)} 项返工零件正在执行或排队中，请等待完成。",
            )
            return
        if missing_preview:
            QMessageBox.information(
                self,
                "提示",
                f"{len(missing_preview)} 项返工零件尚未生成工程图预览，请先完成 SolidWorks 建模出图。",
            )
            return
        QMessageBox.information(
            self,
            "提示",
            "当前没有待复检的返工零件。",
        )

    def _dispatch_qa(self, task_list: List[TaskRecord], *, interactive: bool = True):
        if interactive:
            self._queues_cancelled = False
        elif self._queues_cancelled or self._is_cli_engine_cancelled():
            return
        self._quota_breaker_tripped = False
        self._quota_paused_banner = ""
        non_parts = [t for t in task_list if is_task_non_part(t)]
        if non_parts:
            for np_t in non_parts:
                self.log(f"[质检跳过] {np_t.drawing_number or np_t.task_id}: 非零件图，已跳过视觉质检。")
        ready = [t for t in task_list if self._is_task_qa_ready(t)]
        if not ready:
            if non_parts:
                return
            if interactive:
                QMessageBox.information(self, "提示", "请先完成 SolidWorks 出图后再执行视觉质检。")
            return
        if not self._check_engine_ready(interactive=interactive):
            return

        row_by_id = {t.task_id: r for r, t in enumerate(self.tasks)}

        if self.cfg.ai_engine == "antigravity_bridge":
            batch_path, prompt = AntigravityBridgeManager.export_pending_qa_batch(
                ready, self.cfg.output_dir, max_parallel=self.cfg.max_gemini_workers
            )
            prev_upd = self.tbl.updatesEnabled()
            prev_blk = self.tbl.blockSignals(True)
            self.tbl.setUpdatesEnabled(False)
            try:
                for t in ready:
                    self._remember_prior_qa_status(t)
                    t.qa_status = "等待AGY质检..."
                    r = row_by_id.get(t.task_id)
                    if r is not None:
                        self._populate_row(r, t, keep_checked=True)
            finally:
                self.tbl.blockSignals(prev_blk)
                self.tbl.setUpdatesEnabled(prev_upd)
            if self.current_task_id and self.current_task_id in self.task_map:
                self._show_task_details(self.task_map[self.current_task_id])
            self._update_stats()
            self._refresh_stop_button_state()
            self._save_state()
            QApplication.clipboard().setText(prompt)
            self.log(f"已导出 {len(ready)} 项视觉质检到 {batch_path}，并自动复制指令到剪贴板！")
            if interactive:
                dlg = AntigravityBridgeDialog(
                    "Antigravity 订阅并发视觉质检（实时监听已开启）",
                    batch_path,
                    prompt,
                    len(ready),
                    self.cfg,
                    self,
                    palette=self._theme_palette,
                )
                dlg.exec()
            return

        if interactive:
            self._reset_project_cancel_for_new_run()
        batch_cancel = self._project_cancel_event
        if batch_cancel not in self._batch_cancel_events:
            self._batch_cancel_events.append(batch_cancel)
        prev_upd = self.tbl.updatesEnabled()
        prev_blk = self.tbl.blockSignals(True)
        self.tbl.setUpdatesEnabled(False)
        try:
            for t in ready:
                if self._run_queue.is_active("qa", t.task_id) or self._run_queue.is_pending("qa", t.task_id):
                    continue
                prev_qa_status = t.qa_status
                score, tier_lbl = self._estimate_task_complexity_and_tier(t, "analyze")
                added = self._run_queue.enqueue(
                    "qa",
                    t.task_id,
                    {"cancel_event": batch_cancel, "prev_qa_status": prev_qa_status},
                    priority=10,
                    drawing_number=t.drawing_number,
                    part_name=t.part_name,
                    source_group=t.source_group,
                    complexity_score=score,
                    tier_label=tier_lbl,
                    detail="常规",
                )
                if not added:
                    continue
                self._remember_prior_qa_status(t, prev_qa_status)
                t.qa_status = "排队中"
                r = row_by_id.get(t.task_id)
                if r is not None:
                    self._populate_row(r, t, keep_checked=True)
        finally:
            self.tbl.blockSignals(prev_blk)
            self.tbl.setUpdatesEnabled(prev_upd)
        self._drain_run_queue()
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._update_stats()
        self._refresh_stop_button_state()
        self._refresh_quote_sync_bar()
        self._schedule_save_state()
        if self._run_queue.is_paused():
            self.log(f"队列当前已暂停，已将 {len(ready)} 项视觉质检任务加入等待队列。")
        else:
            self.log(f"已派发 {len(ready)} 项并发视觉质检任务。")

    def _handle_qa_finished(self, runnable, tid: str, report: QAReport):
        was_live = self._is_runnable_live(runnable)
        self._release_runnable(runnable, tick=False)
        if self._closing or not shiboken6.isValid(self):
            return
        self._record_runnable_usage(runnable, tid)
        if not was_live:
            self._tick_running_progress()
            return
        self._on_qa_finished(tid, report)
        self._tick_running_progress()

    def _handle_qa_failed(self, runnable, tid: str, err: str):
        was_live = self._is_runnable_live(runnable)
        self._release_runnable(runnable, tick=False)
        if self._closing or not shiboken6.isValid(self):
            return
        self._record_runnable_usage(runnable, tid)
        if not was_live:
            self._schedule_save_state()
            self._tick_running_progress()
            return
        self._on_qa_failed(tid, err)
        self._tick_running_progress()

    def _run_batch_qa(self):
        checked = self._get_checked_tasks()
        ready = [t for t in checked if self._is_task_qa_ready(t)]
        if not ready:
            self._dispatch_qa(checked)
            return
        passed = [t for t in ready if is_qa_passed(t.qa_status)]
        todo = [t for t in ready if not is_qa_passed(t.qa_status)]
        if passed and todo:
            active_sw_ids = self._active_sw_task_ids()
            reworked_in_todo = [
                t
                for t in todo
                if is_task_reworked_unpassed(t) and not self._is_task_busy_for_qa(t, active_sw_ids)
            ]
            has_rework_split = 0 < len(reworked_in_todo) < len(todo)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("发现已质检通过项")
            box.setText(
                f"已勾选 {len(ready)} 项可质检任务，其中 {len(passed)} 项已通过质检、{len(todo)} 项未过或未检。"
            )
            btn_rework = (
                box.addButton(f"仅复检返工零件 ({len(reworked_in_todo)})", QMessageBox.ButtonRole.AcceptRole)
                if has_rework_split
                else None
            )
            btn_todo = box.addButton(f"仅质检未过/未检 ({len(todo)})", QMessageBox.ButtonRole.AcceptRole)
            btn_all = box.addButton(f"全部重新质检 ({len(ready)})", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_todo)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if btn_rework is not None and clicked == btn_rework:
                self._dispatch_qa(reworked_in_todo)
            elif clicked == btn_todo:
                self._dispatch_qa(todo)
            elif clicked == btn_all:
                self._dispatch_qa(ready)
            return
        if passed and not todo:
            ans = QMessageBox.question(
                self,
                "重新质检确认",
                f"已勾选的 {len(passed)} 项均已通过质检，是否全部重新质检？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._dispatch_qa(ready)
            return
        self._dispatch_qa(ready)

    def _run_single_qa(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_qa([self.task_map[self.current_task_id]])

    def _run_single_rework(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._rework_tasks([self.task_map[self.current_task_id]])

    def _refresh_qa_issues_ui(self, t: TaskRecord) -> None:
        issues = parse_task_qa_issues(t)
        orig_markers, gen_markers = build_defect_markers(issues)
        self.viewer_cmp_left.set_markers(orig_markers)
        self.viewer_cmp_right.set_markers(gen_markers)
        if not hasattr(self, "list_qa_issues"):
            return
        self.list_qa_issues.blockSignals(True)
        try:
            self.list_qa_issues.clear()
            is_3d_only = self.cfg.qa_acceptance_mode == "3d_only"
            has_3d_or_manual = any(
                iss.category == "geometry_3d"
                or iss.defect_type == "missing_feature"
                or iss.source == "manual"
                for iss in issues
            )
            for idx, iss in enumerate(issues, start=1):
                cat_lbl = _QA_CAT_LABELS.get(iss.category, "综合").replace(" ", "")
                dt_lbl = _QA_TYPE_LABELS.get(iss.defect_type, "")
                tag = f"{cat_lbl}/{dt_lbl}" if dt_lbl else cat_lbl
                src_suffix = " [手]" if iss.source == "manual" else ""
                desc = (iss.description or "").strip() or "（无描述）"
                it = QListWidgetItem(f"#{idx} [{tag}] {desc}{src_suffix}")
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                is_focus = (
                    iss.category == "geometry_3d"
                    or iss.defect_type == "missing_feature"
                    or iss.source == "manual"
                )
                checked = (not is_3d_only) or (not has_3d_or_manual) or is_focus
                it.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                it.setData(Qt.ItemDataRole.UserRole, idx - 1)
                self.list_qa_issues.addItem(it)
            if hasattr(self, "qa_bottom_tabs") and self.qa_bottom_tabs.count() > 0:
                self.qa_bottom_tabs.setTabText(0, f"缺陷标记 ({len(issues)})")
        finally:
            self.list_qa_issues.blockSignals(False)

    def _on_qa_issue_list_clicked(self, item: QListWidgetItem) -> None:
        row_idx = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(row_idx, int) and row_idx >= 0:
            mk_idx = row_idx + 1
            self.viewer_cmp_left.highlight_marker(mk_idx, zoom_to=True)
            self.viewer_cmp_right.highlight_marker(mk_idx, zoom_to=True)

    def _on_cmp_marker_clicked(self, index: int) -> None:
        row = index - 1
        if hasattr(self, "list_qa_issues") and 0 <= row < self.list_qa_issues.count():
            self.list_qa_issues.setCurrentRow(row)
        self.viewer_cmp_left.highlight_marker(index, zoom_to=False)
        self.viewer_cmp_right.highlight_marker(index, zoom_to=False)

    def _on_manual_defect_box_drawn(self, y1: int, x1: int, y2: int, x2: int) -> None:
        self.viewer_cmp_left.set_draw_box_mode(False)
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        dlg = ManualDefectDialog(
            t.image_path,
            t.rotation_deg,
            (y1, x1, y2, x2),
            palette=self._theme_palette,
            parent=self,
        )
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted or dlg.created_issue is None:
                return
            issue = dlg.created_issue
            action = dlg.action
        finally:
            dlg.deleteLater()

        issues = parse_task_qa_issues(t)
        issues.append(issue)
        t.qa_issues_json = json.dumps([i.model_dump() for i in issues], ensure_ascii=False)
        self._refresh_qa_issues_ui(t)
        self._refresh_task_row(t.task_id)
        self._schedule_save_state()
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[手动缺陷标记] {t.drawing_number or t.task_id}: 已添加 #{len(issues)} {issue.description}")
        if action == "save_and_patch":
            self._patch_rework_tasks([t], selected_issues_by_tid={t.task_id: [issue]}, force_incremental=True)

    def _delete_selected_manual_issue(self) -> None:
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        cur_item = self.list_qa_issues.currentItem()
        if cur_item is None:
            return
        idx = cur_item.data(Qt.ItemDataRole.UserRole)
        issues = parse_task_qa_issues(t)
        if not isinstance(idx, int) or idx < 0 or idx >= len(issues):
            return
        if issues[idx].source != "manual":
            self.log("[提示] 仅允许删除人工手动添加的缺陷标记。")
            return
        removed = issues.pop(idx)
        t.qa_issues_json = json.dumps([i.model_dump() for i in issues], ensure_ascii=False)
        self._refresh_qa_issues_ui(t)
        self._schedule_save_state()
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[手动缺陷标记] 已删除：{removed.description}")

    def _clear_all_manual_issues(self) -> None:
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        issues = parse_task_qa_issues(t)
        kept = [i for i in issues if i.source != "manual"]
        if len(kept) == len(issues):
            return
        t.qa_issues_json = json.dumps([i.model_dump() for i in kept], ensure_ascii=False)
        self._refresh_qa_issues_ui(t)
        self._schedule_save_state()
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[手动缺陷标记] 已清除 {len(issues) - len(kept)} 条手动标记。")

    def _collect_checked_qa_issues(self, t: TaskRecord) -> List[QAIssue]:
        issues = parse_task_qa_issues(t)
        if (
            self.current_task_id == t.task_id
            and hasattr(self, "list_qa_issues")
            and self.list_qa_issues.count() == len(issues)
        ):
            checked = [
                issues[i]
                for i in range(len(issues))
                if self.list_qa_issues.item(i).checkState() == Qt.CheckState.Checked
            ]
            if checked:
                return checked
        return issues

    def _run_single_patch_rework(self) -> None:
        if self.current_task_id and self.current_task_id in self.task_map:
            t = self.task_map[self.current_task_id]
            selected = self._collect_checked_qa_issues(t)
            self._patch_rework_tasks(
                [t],
                selected_issues_by_tid={t.task_id: selected} if selected else None,
                force_incremental=True,
            )

    def _clear_patch_backup(self, tid: str) -> None:
        bk = self._patch_backups.pop(tid, None)
        self._awaiting_patch_qa.discard(tid)
        self._active_patch_builds.discard(tid)
        cleanup_task_patch_backup(bk)
        if self.current_task_id == tid and hasattr(self, "btn_rollback_patch"):
            self.btn_rollback_patch.setVisible(False)
            self.btn_rollback_patch.setEnabled(False)

    def _rollback_current_patch(self) -> None:
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        t = self.task_map[self.current_task_id]
        backup = self._patch_backups.get(t.task_id)
        if backup is None:
            return
        ok, failed_files = restore_task_patch_backup(t, backup)
        if not ok:
            self.log(
                f"[回滚补丁失败] {t.drawing_number or t.task_id}: 部分文件被占用或无法写入，已保留备份以便重试：{'; '.join(failed_files)}"
            )
            return
        self._clear_patch_backup(t.task_id)
        self._refresh_task_row(t.task_id, refresh_fs=True)
        self._show_task_details(t)
        self._schedule_save_state()
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[回滚补丁] {t.drawing_number or t.task_id}: 已恢复补修前的模型、工程图与脚本。")

    def _patch_rework_tasks(
        self,
        task_list: List[TaskRecord],
        *,
        selected_issues_by_tid: Optional[Dict[str, List[QAIssue]]] = None,
        force_incremental: bool = True,
    ) -> None:
        if self.cfg.ai_engine == "antigravity_bridge":
            QMessageBox.information(
                self,
                "提示",
                "当前为【Antigravity 桥接协作】模式，请先切换为【Antigravity 自动并发】、【Gemini API】、【OpenAI / GPT 兼容 API】或【Codex CLI】以执行局部增量补修。",
            )
            return
        if not self._check_engine_ready(interactive=True):
            return
        if not self._ensure_sw_mode_ready_for_build():
            return

        busy_sw_ids = self._queued_and_active_sw_task_ids()

        try:
            enq_params = inspect.signature(self.sw_worker.enqueue_build).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in enq_params.values())
            supports_patch_payload = has_var_kw or ("patch_payload" in enq_params)
            supports_cfg_snap = has_var_kw or ("cfg_snapshot" in enq_params)
        except (TypeError, ValueError):
            supports_patch_payload = False
            supports_cfg_snap = False

        fallback_tasks: List[TaskRecord] = []
        for t in task_list:
            if t.get_spec() is None or is_task_non_part(t):
                continue
            if self._is_task_busy_for_rework(t, busy_sw_ids):
                continue
            target_issues = (
                list(selected_issues_by_tid.get(t.task_id, []))
                if selected_issues_by_tid is not None
                else filter_issues_for_rework(
                    parse_task_qa_issues(t),
                    acceptance_mode=self.cfg.qa_acceptance_mode,
                )
            )
            eligible, reason = can_use_incremental_patch(
                t, target_issues, force_incremental=force_incremental
            )
            if not eligible:
                self.log(f"[局部补修回退全量] {t.drawing_number or t.task_id}: {reason}")
                fallback_tasks.append(t)
                continue

            old_bk = self._patch_backups.pop(t.task_id, None)
            cleanup_task_patch_backup(old_bk)
            backup = create_task_patch_backup(t, self.cfg.output_dir)
            self._patch_backups[t.task_id] = backup

            prev_round = t.qa_repair_round
            prev_qa_status = t.qa_status
            prev_sw_status = t.sw_status
            was_pending = t.sw_status == "排队中"
            had_prior_qa_status = t.task_id in self._qa_prev_status
            prev_qa_map_val = self._qa_prev_status.get(t.task_id)

            self._queues_cancelled = False
            self._quota_breaker_tripped = False
            self._quota_paused_banner = ""
            self._reset_project_cancel_for_new_run()
            t.qa_repair_round = int(t.qa_repair_round or 0) + 1
            self._remember_prior_qa_status(t)
            t.qa_status = f"局部补修({t.qa_repair_round})"
            t.sw_status = "排队中"

            enq_kw: Dict[str, object] = {
                "high_priority": True,
                "repair_mode": "patch_3d",
            }
            if supports_patch_payload:
                enq_kw["patch_payload"] = {
                    "target_issues": [iss.model_dump() for iss in target_issues],
                    "force_incremental": force_incremental,
                    "explicit_selection": selected_issues_by_tid is not None,
                }
            if supports_cfg_snap:
                enq_kw["cfg_snapshot"] = dataclasses.replace(self.cfg)
            queued = self.sw_worker.enqueue_build(t, **enq_kw)
            if queued is False and not was_pending:
                t.qa_repair_round = prev_round
                t.qa_status = prev_qa_status
                t.sw_status = prev_sw_status
                if had_prior_qa_status and prev_qa_map_val is not None:
                    self._qa_prev_status[t.task_id] = prev_qa_map_val
                else:
                    self._qa_prev_status.pop(t.task_id, None)
                self._clear_patch_backup(t.task_id)
                self._refresh_task_row(t.task_id)
                if self.current_task_id == t.task_id:
                    self._show_task_details(t)
                self.log(
                    f"[局部补修入队失败] {t.drawing_number or t.task_id}: SolidWorks 队列不可用（可能正在关闭），已恢复原状态并清理备份。"
                )
                continue

            self._active_patch_builds.add(t.task_id)
            self._active_rework_kinds[t.task_id] = "patch_3d"
            self._refresh_task_row(t.task_id)
            if self.current_task_id == t.task_id and hasattr(self, "btn_rollback_patch"):
                self.btn_rollback_patch.setVisible(True)
                self.btn_rollback_patch.setEnabled(True)
            self.log(
                f"[局部补修] {t.drawing_number or t.task_id}: 已入队增量补丁（{len(target_issues)} 条缺陷，已自动备份原模型）。"
            )

        if fallback_tasks:
            self._rework_tasks(fallback_tasks)

    def _rework_tasks(self, task_list: List[TaskRecord]) -> None:
        if self.cfg.ai_engine == "antigravity_bridge":
            QMessageBox.information(
                self,
                "提示",
                "当前为【Antigravity 桥接协作】模式，请先切换为【Antigravity 自动并发】、【Gemini API】、【OpenAI / GPT 兼容 API】或【Codex CLI】以执行自动返工修正。",
            )
            return
        if not self._check_engine_ready(interactive=True):
            return
        busy_sw_ids = self._queued_and_active_sw_task_ids()
        dispatched = 0
        skipped_active = 0
        for t in task_list:
            if t.get_spec() is None or is_task_non_part(t):
                continue
            if self._is_task_busy_for_rework(t, busy_sw_ids):
                skipped_active += 1
                continue
            feedback = ""
            if self.cfg.qa_acceptance_mode == "3d_only":
                parsed_issues = parse_task_qa_issues(t)
                has_3d_or_manual = any(
                    iss.category == "geometry_3d"
                    or iss.defect_type == "missing_feature"
                    or iss.source == "manual"
                    for iss in parsed_issues
                )
                if has_3d_or_manual:
                    focused = filter_issues_for_rework(parsed_issues, acceptance_mode="3d_only")
                    feedback = format_qa_issues_for_patch(focused)
            if not feedback:
                feedback = (t.qa_last_issues or "").strip() or (t.qa_summary or "").strip()
            if REWORK_LESSONS_HEADER in feedback:
                feedback = feedback.split(REWORK_LESSONS_HEADER, 1)[0].strip()
            if not feedback:
                feedback = "视觉质检未通过，请逐像素复核原蓝图与 3D 模型几何特征并修正。"
            lessons_block = format_recent_rework_lessons(t, max_items=2)
            repair_feedback = (
                f"{feedback}\n\n{lessons_block}"
                if lessons_block and REWORK_LESSONS_HEADER not in feedback
                else feedback
            )
            self._queues_cancelled = False
            self._quota_breaker_tripped = False
            self._quota_paused_banner = ""
            self._reset_project_cancel_for_new_run()
            self._clear_patch_backup(t.task_id)
            self._snapshot_task_if_recoverable(t)
            t.qa_repair_round = int(t.qa_repair_round or 0) + 1
            t.qa_last_issues = feedback
            t.rework_pending = True
            self._remember_prior_qa_status(t)
            t.qa_status = f"自愈纠错({t.qa_repair_round})"
            t.analyze_status = "排队中"
            self._qa_repair_pending_build.add(t.task_id)
            self._active_rework_kinds[t.task_id] = "full_rework"
            self._refresh_task_row(t.task_id)
            self.log(f"[手动返工] {t.drawing_number}: 第 {t.qa_repair_round} 轮缺陷引导重读修正并重建...")
            self._dispatch_qa_repair_analyze(t, repair_feedback)
            dispatched += 1
        if skipped_active and not dispatched:
            self.log(f"[返工跳过] 选中的 {skipped_active} 项任务当前正在执行或排队中，请稍后再试。")

    def _open_current_qa_detail_dialog(self) -> None:
        if self.current_task_id and self.current_task_id in self.task_map:
            self._open_qa_detail_dialog(self.task_map[self.current_task_id])

    def _open_qa_detail_dialog(self, task: TaskRecord) -> None:
        dlg = QADetailDialog(task, parent=self, palette=self._theme_palette)
        try:
            accepted = dlg.exec() == QDialog.DialogCode.Accepted
            action = dlg.selected_action
            manual_modified = bool(getattr(dlg, "manual_issues_modified", False))
            dlg_issues_json = task.qa_issues_json
        finally:
            dlg.deleteLater()
        fresh = self.task_map.get(task.task_id)
        if fresh is None:
            return
        if manual_modified:
            fresh.qa_issues_json = dlg_issues_json
            self._refresh_task_row(fresh.task_id)
            if self.current_task_id == fresh.task_id:
                self._refresh_qa_issues_ui(fresh)
            self._schedule_save_state()
            self._save_task_sidecar_if_enabled(fresh)
        if not accepted:
            return
        if action == "run_qa":
            self._dispatch_qa([fresh], interactive=True)
        elif action == "patch_3d":
            self._patch_rework_tasks([fresh], force_incremental=True)
        elif action == "rework_3d":
            self._rework_tasks([fresh])
        elif action == "reannotate_2d":
            self._queues_cancelled = False
            self._reset_project_cancel_for_new_run()
            fresh.qa_repair_round = 0
            fresh.qa_reannotate_round = 0
            fresh.rework_pending = False
            self._qa_repair_pending_build.discard(fresh.task_id)
            self._active_rework_kinds[fresh.task_id] = "reannotate_2d"
            self._dispatch_sw([fresh], high_priority=True, repair_mode="reannotate_2d")
        elif action == "mark_pass":
            self._mark_task_qa_passed_manually(fresh)
        elif action == "open_pdf":
            self._open_path_external(fresh.pdf_path, "PDF")

    def _mark_task_qa_passed_manually(self, t: TaskRecord) -> None:
        self._qa_prev_status.pop(t.task_id, None)
        t.qa_status = "通过(人工)"
        t.qa_last_issues = ""
        t.rework_pending = False
        self._qa_repair_pending_build.discard(t.task_id)
        marker = "[人工复核] 已手动标记通过。"
        cur_sum = (t.qa_summary or "").strip()
        if marker not in cur_sum:
            t.qa_summary = f"{cur_sum}\n{marker}".strip() if cur_sum else marker
        self._refresh_task_row(t.task_id)
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[质检人工通过] {t.drawing_number} 已手动标记为通过。")

    def _mark_qa_passed_manually(self) -> None:
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        self._mark_task_qa_passed_manually(self.task_map[self.current_task_id])

    def _dispatch_qa_repair_analyze(self, task: TaskRecord, feedback: str) -> None:
        """Dispatch an autonomous QA closed-loop re-analyze + forced SW rebuild pass."""
        if self._project_cancel_event.is_set():
            self._project_cancel_event = threading.Event()
        batch_cancel = self._project_cancel_event
        if batch_cancel not in self._batch_cancel_events:
            self._batch_cancel_events.append(batch_cancel)
        score, tier_lbl = self._estimate_task_complexity_and_tier(
            task, "analyze", repair_feedback=feedback
        )
        self._run_queue.enqueue(
            "ai",
            task.task_id,
            {
                "cancel_event": batch_cancel,
                "repair_feedback": feedback,
                "previous_spec": task.get_spec(),
                "previous_script": task.custom_script,
                "force_auto_build": True,
            },
            priority=5,
            front=True,
            drawing_number=task.drawing_number,
            part_name=task.part_name,
            source_group=task.source_group,
            complexity_score=score,
            tier_label=tier_lbl,
            detail="返工纠错",
        )
        self._drain_run_queue()
        self._refresh_stop_button_state()

    def _sync_qa_acceptance_mode_actions(self) -> None:
        is_3d_only = self.cfg.qa_acceptance_mode == "3d_only"
        for attr in ("act_qa_3d_only_mode", "act_sel_qa_3d_only_mode"):
            act = getattr(self, attr, None)
            if act is not None:
                act.blockSignals(True)
                act.setChecked(is_3d_only)
                act.blockSignals(False)

    def _re_evaluate_qa_statuses_for_acceptance_mode(self) -> Tuple[int, int, int]:
        changed = 0
        q = self.ed_search.text().strip().lower()
        selected_group = ""
        if hasattr(self, "cb_group_filter") and self.cb_group_filter.count() > 0:
            selected_group = str(self.cb_group_filter.currentData() or "")
        prev_updates = self.tbl.updatesEnabled()
        prev_block = self.tbl.blockSignals(True)
        self.tbl.setUpdatesEnabled(False)
        try:
            for r, t in enumerate(self.tasks):
                result = evaluate_task_qa_acceptance(
                    t,
                    mode=self.cfg.qa_acceptance_mode,
                    threshold=self.cfg.qa_pass_score_threshold,
                )
                if result is None:
                    continue
                _passed, new_status = result
                if t.qa_status != new_status:
                    t.qa_status = new_status
                    changed += 1
                    if r < self.tbl.rowCount():
                        self._populate_row(r, t, keep_checked=True)
                        hide = self._should_hide_task_row(t, query=q, selected_group=selected_group)
                        if hide != self.tbl.isRowHidden(r):
                            self.tbl.setRowHidden(r, hide)
        finally:
            self.tbl.blockSignals(prev_block)
            self.tbl.setUpdatesEnabled(prev_updates)
        if self.current_task_id and self.current_task_id in self.task_map:
            self._show_task_details(self.task_map[self.current_task_id])
        self._update_stats()
        self._refresh_selection_and_pipeline_counts()
        self._refresh_project_panel(refresh_fs=False)
        self._schedule_save_state()
        total_passed = sum(1 for t in self.tasks if is_qa_passed(t.qa_status))
        total_failed = sum(1 for t in self.tasks if is_qa_failed(t.qa_status))
        return (changed, total_passed, total_failed)

    def _set_qa_acceptance_mode(self, mode: str, *, save_cfg: bool = True) -> None:
        norm_mode = mode if mode in QA_ACCEPTANCE_MODES else "3d_and_2d"
        self.cfg.qa_acceptance_mode = norm_mode
        self._sync_qa_acceptance_mode_actions()
        if save_cfg:
            if self.embedded_in_shell:
                self.cfg.save_preserving_shell_session()
            else:
                self.cfg.save()
        changed, total_passed, total_failed = self._re_evaluate_qa_statuses_for_acceptance_mode()
        self.log(
            f"[验收口径] 已切换为：{QA_ACCEPTANCE_MODES[norm_mode]}（及格线 {self.cfg.qa_pass_score_threshold}）| "
            f"变更 {changed} 项，通过 {total_passed} / 未通过 {total_failed}（0 Token）"
        )

    def _on_qa_finished(self, tid: str, report: QAReport):
        if self._closing or not shiboken6.isValid(self):
            return
        self._run_queue.mark_finished("qa", tid)
        t = self.task_map.get(tid)
        if not t:
            return
        prev_qa_3d = t.qa_3d_score
        prev_qa_score = t.qa_score
        was_patch_qa = tid in self._awaiting_patch_qa
        if was_patch_qa:
            self._awaiting_patch_qa.discard(tid)
        was_post_rework = bool(t.rework_awaiting_qa)
        rw_kind = (t.rework_last_kind or "").strip() or (
            "patch_3d" if was_patch_qa else "full_rework"
        )
        t.rework_awaiting_qa = False
        t.rework_last_kind = ""
        t.qa_score = report.score
        t.qa_3d_score = report.geometry_3d_score
        t.qa_2d_score = report.drawing_2d_score
        t.qa_orig_dim_count = report.orig_dim_count
        t.qa_gen_dim_count = report.gen_dim_count
        t.qa_issues_json = json.dumps(
            [iss.model_dump() for iss in report.issues],
            ensure_ascii=False,
        )
        prev_map = getattr(self, "_qa_prev_status", None)
        if isinstance(prev_map, dict):
            prev_map.pop(tid, None)
        effective_passed, qa_status_text = evaluate_qa_report_acceptance(
            report,
            mode=self.cfg.qa_acceptance_mode,
            threshold=self.cfg.qa_pass_score_threshold,
        )
        t.qa_status = qa_status_text
        if effective_passed:
            t.qa_last_issues = ""
            t.rework_pending = False
        else:
            t.qa_last_issues = format_qa_rework_feedback(report)
        header_parts = [f"评分：{report.score}/100"]
        if report.geometry_3d_score is not None or report.drawing_2d_score is not None:
            s3 = str(report.geometry_3d_score) if report.geometry_3d_score is not None else "-"
            s2 = str(report.drawing_2d_score) if report.drawing_2d_score is not None else "-"
            header_parts.append(f"3D:{s3} / 2D:{s2}")
        if report.orig_dim_count is not None or report.gen_dim_count is not None:
            g_cnt = str(report.gen_dim_count) if report.gen_dim_count is not None else "-"
            o_cnt = str(report.orig_dim_count) if report.orig_dim_count is not None else "-"
            header_parts.append(f"标注覆盖：{g_cnt}/{o_cnt}")
        if self.cfg.qa_acceptance_mode == "3d_only" and effective_passed and not report.passed:
            conclusion_text = "通过(3D达标)"
        else:
            conclusion_text = "通过" if effective_passed else "需修改"
        header_parts.append(f"结论：{conclusion_text}")
        lines = [" | ".join(header_parts), f"摘要：{report.summary}"]
        for iss in report.issues:
            lines.append(f"- [{iss.severity.upper()}] {iss.description}" + (f" -> 建议：{iss.suggested_fix}" if iss.suggested_fix else ""))
        t.qa_summary = "\n".join(lines)
        self._refresh_task_row(tid)
        self._record_batch_progress("ok")
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[视觉质检] {t.drawing_number}: {t.qa_status} | {report.summary}")

        if was_patch_qa and tid in self._patch_backups:
            new_3d = report.geometry_3d_score
            new_score = report.score
            regressed_3d = (
                new_3d is not None and prev_qa_3d is not None and int(new_3d) < int(prev_qa_3d) - 2
            )
            regressed_overall = (
                new_3d is None
                and prev_qa_score is not None
                and int(new_score) < int(prev_qa_score) - 5
            )
            if regressed_3d or regressed_overall:
                backup = self._patch_backups.get(tid)
                if backup is not None:
                    ok, failed_files = restore_task_patch_backup(t, backup)
                    if not ok:
                        self.log(
                            f"[补丁防退化回滚失败] {t.drawing_number or tid}: 文件无法写入，已保留备份以便手动重试：{'; '.join(failed_files)}"
                        )
                        return
                    self._clear_patch_backup(tid)
                rw_fail_cnt = record_task_rework_failure(
                    t,
                    kind="patch_rollback",
                    qa_score=report.score,
                    qa_3d_score=report.geometry_3d_score,
                    qa_2d_score=report.drawing_2d_score,
                    model=t.ai_model_used,
                    issues=report.issues,
                    summary=f"补修后评分退化: {report.summary[:140]}",
                )
                self._refresh_task_row(tid, refresh_fs=True)
                if self.current_task_id == tid:
                    self._show_task_details(t)
                self._schedule_save_state()
                self._save_task_sidecar_if_enabled(t)
                self.log(f"[返工仍未通过 #{rw_fail_cnt}] {t.drawing_number or tid}: 补修后评分退化已回滚")
                self.log(
                    f"[补丁防退化自动回滚] {t.drawing_number or tid}: "
                    f"3D 评分 {prev_qa_3d} -> {new_3d}（综合 {prev_qa_score} -> {new_score}），"
                    "已自动恢复补修前模型与脚本。"
                )
                return

        if was_post_rework and not effective_passed:
            rw_fail_cnt = record_task_rework_failure(
                t,
                kind=rw_kind,
                qa_score=report.score,
                qa_3d_score=report.geometry_3d_score,
                qa_2d_score=report.drawing_2d_score,
                model=t.ai_model_used,
                issues=report.issues,
                summary=report.summary,
            )
            self._refresh_task_row(tid)
            if self.current_task_id == tid:
                self._show_task_details(t)
            self._save_task_sidecar_if_enabled(t)
            self.log(f"[返工仍未通过 #{rw_fail_cnt}] {t.drawing_number or tid}: 质检仍未通过 ({report.score}分)")

        is_3d_only_mode = self.cfg.qa_acceptance_mode == "3d_only"
        if (
            not (is_3d_only_mode and effective_passed)
            and self.cfg.auto_qa_repair_rounds > 0
            and self.cfg.auto_qa_after_sw
            and self.cfg.ai_engine in ("antigravity_cli", "gemini_api", "openai_api", "codex_cli")
            and not self._closing
            and not self._queues_cancelled
            and not self._is_cli_engine_cancelled()
            and not self._quota_breaker_tripped
            and t.qa_repair_round < self.cfg.auto_qa_repair_rounds
            and bool(t.image_path)
            and os.path.exists(t.image_path)
            and self._check_engine_ready(interactive=False)
        ):
            repair_action = classify_qa_repair_action(
                report,
                threshold=self.cfg.qa_pass_score_threshold,
                mass_diff_pct=t.mass_diff_pct,
                failed_boss_count=t.failed_boss_count,
                failed_cut_count=t.failed_cut_count,
                unconsumed_sketch_count=t.unconsumed_sketch_count,
            )
            if is_3d_only_mode and repair_action != "rebuild_3d":
                if (
                    report.geometry_3d_score is not None
                    and int(report.geometry_3d_score) < int(self.cfg.qa_pass_score_threshold)
                ):
                    repair_action = "rebuild_3d"
                else:
                    repair_action = "none"
            if repair_action == "reannotate_2d":
                s3_txt = str(report.geometry_3d_score) if report.geometry_3d_score is not None else "-"
                if t.qa_reannotate_round >= 1:
                    self.log(
                        f"[{t.drawing_number}] 3D 几何已达标 ({s3_txt}分)，2D 工程图已重出 1 轮，停止重复重出图。"
                    )
                    return
                t.qa_reannotate_round += 1
                self._remember_prior_qa_status(t)
                t.qa_status = f"重出2D({t.qa_reannotate_round}/1)"
                self._refresh_task_row(tid)
                self.log(
                    f"[{t.drawing_number}] 3D 几何已达标 ({s3_txt}分)，仅对 2D 工程图执行第 {t.qa_reannotate_round} 轮重标注/重出图（跳过 3D 重建）。"
                )
                self._active_rework_kinds[tid] = "reannotate_2d"
                self._dispatch_sw([t], high_priority=True, repair_mode="reannotate_2d")
            elif repair_action == "rebuild_3d":
                need_repair, feedback = needs_qa_repair(report, self.cfg.qa_pass_score_threshold)
                if (
                    is_3d_only_mode
                    and not effective_passed
                    and not need_repair
                    and report.geometry_3d_score is not None
                    and int(report.geometry_3d_score) < int(self.cfg.qa_pass_score_threshold)
                ):
                    need_repair = True
                    feedback = (
                        format_qa_rework_feedback(report)
                        or f"3D 几何评分未达标（当前 3D:{report.geometry_3d_score}，及格线：{self.cfg.qa_pass_score_threshold}），请重新核对 3D 特征与关键尺寸。"
                    )
                if need_repair:
                    self._snapshot_task_if_recoverable(t)
                    t.qa_repair_round += 1
                    self._remember_prior_qa_status(t)
                    t.qa_status = f"自愈纠错({t.qa_repair_round}/{self.cfg.auto_qa_repair_rounds})"
                    t.analyze_status = "排队中"
                    self._qa_repair_pending_build.add(tid)
                    self._active_rework_kinds[tid] = "full_rework"
                    self._refresh_task_row(tid)
                    self.log(
                        f"[{t.drawing_number}] 视觉质检第 {t.qa_repair_round} 轮未达标 ({report.score}分)，自动回灌缺陷重新识图并重建..."
                    )
                    self._dispatch_qa_repair_analyze(t, feedback)

    def _on_qa_failed(self, tid: str, err: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._run_queue.mark_finished("qa", tid)
        self._qa_repair_pending_build.discard(tid)
        if is_quota_exhausted_error(err):
            t = self.task_map.get(tid)
            if not t:
                self._qa_prev_status.pop(tid, None)
                self._handle_quota_exhausted("视觉质检", None, err)
                return
            t.rework_pending = False
            if tid in self._qa_prev_status or any(
                k in (t.qa_status or "") for k in ("排队", "质检中", "等待AGY", "自愈纠错", "重出2D")
            ):
                t.qa_status = self._restore_prior_qa_status(t)
            self._refresh_task_row(tid)
            self._schedule_save_state()
            self._handle_quota_exhausted("视觉质检", t, err)
            return
        self._qa_prev_status.pop(tid, None)
        t = self.task_map.get(tid)
        if not t:
            return
        t.rework_pending = False
        t.qa_status = "质检失败"
        t.qa_summary = err
        self._refresh_task_row(tid)
        self._record_batch_progress("fail")
        self.log(f"[视觉质检失败] {t.drawing_number}: {err}")

    # ------------------------------------------------------------------
    # SolidWorks Single-Queue Execution
    # ------------------------------------------------------------------
    def _is_sw_build_active(self) -> bool:
        return (
            callable(getattr(self.sw_worker, "is_busy_with_builds", None))
            and bool(self.sw_worker.is_busy_with_builds())
        ) or any(kind == "sw" for kind, _ in self._running_jobs)

    def _initial_sw_status_text(self) -> str:
        mode = self.cfg.sw_execution_mode
        if mode == "disabled":
            return "仅识图与工艺 (免SW)"
        if mode == "remote":
            target = (self.cfg.sw_remote_url or "").strip() or "未配置地址"
            return f"远程 SW 建模机: {target}"
        if self.cfg.sw_connect_on_startup:
            return "SolidWorks: 正在连接... [无头]" if self.cfg.sw_headless_mode else "SolidWorks: 正在连接..."
        return "SolidWorks: 按需连接 [无头]" if self.cfg.sw_headless_mode else "SolidWorks: 按需连接"

    def _on_sw_status_clicked(self) -> None:
        mode = self.cfg.sw_execution_mode
        if mode == "disabled":
            self._open_settings(tab_index=2)
            return
        if mode == "remote" and not (self.cfg.sw_remote_url or "").strip():
            self._open_settings(tab_index=2)
            return
        self.sw_worker.enqueue_check_connection()

    def _ensure_sw_mode_ready_for_build(self) -> bool:
        if self.cfg.sw_execution_mode != "disabled":
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("当前为仅识图与工艺模式")
        box.setText(
            "当前 SW 执行模式为「仅识图与工艺模式（免 SW / 不连接）」，无法直接执行 3D 建模与出图。\n\n"
            "是否打开【系统设置 -> SolidWorks 建模机与输出】切换为「本机 SolidWorks」或「远程 SW 建模机」？"
        )
        btn_open = box.addButton("打开建模机设置", QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton("暂不建模", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_open)
        box.setEscapeButton(btn_cancel)
        box.exec()
        if box.clickedButton() == btn_open:
            self._open_settings(tab_index=2)
        return False

    def _get_sw_remote_server_holder(self):
        parent_obj = self.parent()
        while parent_obj is not None:
            getter = getattr(parent_obj, "get_sw_remote_server", None)
            setter = getattr(parent_obj, "set_sw_remote_server", None)
            if callable(getter) and callable(setter):
                return getter, setter
            parent_obj = parent_obj.parent()
        return (
            lambda: self._sw_remote_server,
            lambda srv: setattr(self, "_sw_remote_server", srv),
        )

    def _sync_shared_sw_config_to_shell(self) -> None:
        if not self.embedded_in_shell:
            return
        parent_obj = self.parent()
        while parent_obj is not None:
            sync_fn = getattr(parent_obj, "sync_shared_sw_config", None)
            if callable(sync_fn):
                sync_fn(self.cfg, exclude_project_id=self.project_id)
                return
            parent_obj = parent_obj.parent()

    def _apply_remote_sw_client_config(self, updates: Dict[str, Any]) -> None:
        old_mode = self.cfg.sw_execution_mode
        old_url = self.cfg.sw_remote_url
        old_token = self.cfg.sw_remote_token
        allowed: Dict[str, Any] = {}
        for key in (
            "sw_execution_mode",
            "sw_remote_url",
            "sw_remote_token",
            "sw_remote_timeout_sec",
        ):
            if key in updates:
                allowed[key] = updates[key]
        if not allowed:
            return
        cfg_copy = dataclasses.replace(self.cfg, **allowed)
        if self.embedded_in_shell:
            cfg_copy.save_preserving_shell_session()
        else:
            cfg_copy.save()
        self.cfg = cfg_copy
        self.sw_worker.update_config(dataclasses.replace(self.cfg))
        self._refresh_sw_status_display()
        self._sync_shared_sw_config_to_shell()
        changed = (
            self.cfg.sw_execution_mode != old_mode
            or self.cfg.sw_remote_url != old_url
            or self.cfg.sw_remote_token != old_token
        )
        if changed:
            if self.cfg.sw_execution_mode == "remote":
                self.sw_worker.enqueue_check_connection()
                self.log(f"已切换为远程 SW 建模机模式（{self.cfg.sw_remote_url}），正在检测连通性...")
            elif self.cfg.sw_execution_mode == "disabled":
                self.log("已切换为仅识图与工艺模式（免 SW / 不连接）。")
            else:
                self.log("已切换为本机 SolidWorks（按需连接）模式。")

    def _open_sw_remote_server_dialog(self) -> None:
        getter, setter = self._get_sw_remote_server_holder()
        dlg = SWRemoteServerDialog(
            server_getter=getter,
            server_setter=setter,
            default_headless=bool(self.cfg.sw_headless_mode),
            default_parallel=int(self.cfg.sw_parallel_workers),
            theme=self.cfg.theme,
            parent=self,
            palette=self._theme_palette,
            config_getter=lambda: self.cfg,
            config_applier=self._apply_remote_sw_client_config,
        )
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _dispatch_sw(
        self,
        task_list: List[TaskRecord],
        *,
        high_priority: bool = False,
        repair_mode: str = "rebuild_3d",
        preserve_rework_kind: bool = False,
    ):
        keep_rw = bool(preserve_rework_kind) or repair_mode in ("patch_3d", "reannotate_2d")
        if not self._ensure_sw_mode_ready_for_build():
            for t in task_list:
                self._active_rework_kinds.pop(t.task_id, None)
            return
        non_parts = [t for t in task_list if is_task_non_part(t)]
        if non_parts:
            for np_t in non_parts:
                self._active_rework_kinds.pop(np_t.task_id, None)
                spec = np_t.get_spec()
                if spec is not None:
                    _sync_task_non_part_status(np_t, spec)
                self.log(f"[SW跳过] {np_t.drawing_number or np_t.task_id}: 非零件图，已跳过 3D 建模。")
        ready = [t for t in task_list if t.get_spec() is not None and not is_task_non_part(t)]
        if not ready:
            for t in task_list:
                self._active_rework_kinds.pop(t.task_id, None)
            if non_parts:
                return
            QMessageBox.information(self, "提示", "选中项尚无结构化参数 JSON。请先执行【1. 识图】或点击【示例样板】。")
            return
        if not high_priority:
            to_queue = [t for t in ready if t.sw_status != "建模中..."]
            if not to_queue:
                self.log("选中零件正在 SolidWorks 中建模，无需重复入队。")
                return
        else:
            to_queue = ready
        self._quota_breaker_tripped = False
        self._quota_paused_banner = ""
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
        try:
            enq_params = inspect.signature(self.sw_worker.enqueue_build).parameters
            supports_cfg_snap = (
                "cfg_snapshot" in enq_params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in enq_params.values())
            )
        except (TypeError, ValueError):
            supports_cfg_snap = False
        prev_upd = self.tbl.updatesEnabled()
        prev_blk = self.tbl.blockSignals(True)
        self.tbl.setUpdatesEnabled(False)
        try:
            for t in to_queue:
                was_pending = t.sw_status == "排队中"
                enq_kw: Dict[str, object] = {}
                if high_priority:
                    enq_kw["high_priority"] = True
                if repair_mode == "reannotate_2d":
                    enq_kw["repair_mode"] = "reannotate_2d"
                if supports_cfg_snap:
                    enq_kw["cfg_snapshot"] = dataclasses.replace(self.cfg)
                queued = self.sw_worker.enqueue_build(t, **enq_kw)
                if first_queued is None:
                    first_queued = queued
                    first_was_pending = was_pending
                if repair_mode != "patch_3d" and (queued is not False or was_pending):
                    self._clear_patch_backup(t.task_id)
                if queued is False:
                    if was_pending:
                        refreshed_count += 1
                    else:
                        if t.sw_status != "建模中...":
                            self._active_rework_kinds.pop(t.task_id, None)
                        rejected_count += 1
                    continue
                added_count += 1
                if not keep_rw:
                    self._active_rework_kinds.pop(t.task_id, None)
                    t.rework_awaiting_qa = False
                    t.rework_last_kind = ""
                if t.sw_status != "建模中...":
                    t.sw_status = "排队中"
                    r = row_by_id.get(t.task_id)
                    if r is not None:
                        self._populate_row(r, t, keep_checked=True)
                    any_row_updated = True
        finally:
            self.tbl.blockSignals(prev_blk)
            self.tbl.setUpdatesEnabled(prev_upd)

        if any_row_updated:
            if self.current_task_id and self.current_task_id in self.task_map:
                self._show_task_details(self.task_map[self.current_task_id])
            self._update_stats()
            self._refresh_stop_button_state()
            self._schedule_save_state()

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
        if not self._ensure_sw_mode_ready_for_build():
            return
        checked = self._get_checked_tasks()
        ready = [t for t in checked if t.get_spec() is not None and not is_task_non_part(t)]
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
                self._queues_cancelled = False
                self._reset_project_cancel_for_new_run()
                for t in todo:
                    t.qa_repair_round = 0
                    t.qa_reannotate_round = 0
                    self._qa_repair_pending_build.discard(t.task_id)
                self._dispatch_sw(todo)
            elif clicked == btn_all:
                self._queues_cancelled = False
                self._reset_project_cancel_for_new_run()
                for t in ready:
                    t.qa_repair_round = 0
                    t.qa_reannotate_round = 0
                    self._qa_repair_pending_build.discard(t.task_id)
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
                self._queues_cancelled = False
                self._reset_project_cancel_for_new_run()
                for t in ready:
                    t.qa_repair_round = 0
                    t.qa_reannotate_round = 0
                    self._qa_repair_pending_build.discard(t.task_id)
                self._dispatch_sw(ready)
            return
        self._queues_cancelled = False
        self._reset_project_cancel_for_new_run()
        for t in ready:
            t.qa_repair_round = 0
            t.qa_reannotate_round = 0
            self._qa_repair_pending_build.discard(t.task_id)
        self._dispatch_sw(ready)

    def _run_single_sw_for_task(self, t: TaskRecord) -> None:
        if not self._ensure_sw_mode_ready_for_build():
            return
        self._queues_cancelled = False
        self._reset_project_cancel_for_new_run()
        t.qa_repair_round = 0
        t.qa_reannotate_round = 0
        t.rework_pending = False
        self._qa_repair_pending_build.discard(t.task_id)
        self._dispatch_sw([t], high_priority=True)

    def _run_single_sw(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._run_single_sw_for_task(self.task_map[self.current_task_id])

    def _has_drawing_export_enabled(self) -> bool:
        return bool(self.cfg.export_slddrw or self.cfg.export_pdf or self.cfg.export_dwg)

    def _dispatch_redraw_only_targets(self, targets: List[TaskRecord], *, high_priority: bool = False) -> None:
        self._queues_cancelled = False
        self._reset_project_cancel_for_new_run()
        for t in targets:
            t.qa_repair_round = 0
            t.qa_reannotate_round = 0
            t.rework_pending = False
            self._qa_repair_pending_build.discard(t.task_id)
            self._active_rework_kinds.pop(t.task_id, None)
            t.rework_awaiting_qa = False
            t.rework_last_kind = ""
        self._dispatch_sw(targets, high_priority=high_priority, repair_mode="reannotate_2d")

    def _run_batch_redraw_only(self):
        if not self._ensure_sw_mode_ready_for_build():
            return
        if not self._has_drawing_export_enabled():
            QMessageBox.information(
                self,
                "未启用工程图输出格式",
                "当前未勾选任何 2D 工程图输出格式（.SLDDRW / .PDF / .DWG），请先在输出设置中至少启用一项。",
            )
            return
        checked = self._get_checked_tasks()
        eligible = [
            t
            for t in checked
            if t.get_spec() is not None
            and not is_task_non_part(t)
            and bool(t.part_path)
            and os.path.isfile(t.part_path)
        ]
        skipped_cnt = len(checked) - len(eligible)
        if not eligible:
            QMessageBox.information(
                self,
                "提示",
                "已勾选中没有可复用已有 .SLDPRT 的零件（需已有规格 JSON、非零件图跳过且硬盘存在 .SLDPRT）。",
            )
            return
        skip_note = f"\n（另有 {skipped_cnt} 项因无规格/非零件/缺少 .SLDPRT 已跳过）" if skipped_cnt > 0 else ""
        passed = [t for t in eligible if is_qa_passed(t.qa_status)]
        need_redraw = [t for t in eligible if not is_qa_passed(t.qa_status)]
        if passed and need_redraw:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("发现已质检通过项")
            box.setText(
                f"已勾选 {len(eligible)} 项可重出工程图，其中 {len(passed)} 项已通过质检、{len(need_redraw)} 项未过或未检。{skip_note}"
            )
            btn_need = box.addButton(f"仅重出未过/未检 ({len(need_redraw)})", QMessageBox.ButtonRole.AcceptRole)
            btn_all = box.addButton(f"全部重出 ({len(eligible)})", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_need)
            box.setEscapeButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_need:
                self._dispatch_redraw_only_targets(need_redraw)
            elif clicked == btn_all:
                self._dispatch_redraw_only_targets(eligible)
            return
        if passed and not need_redraw:
            ans = QMessageBox.question(
                self,
                "重出工程图确认",
                f"已勾选的 {len(passed)} 项均已通过质检，是否全部重新生成工程图（复用已有 3D）？{skip_note}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._dispatch_redraw_only_targets(eligible)
            return
        if len(eligible) > 1:
            ans = QMessageBox.question(
                self,
                "批量重出工程图确认",
                f"确定复用硬盘已有 .SLDPRT 为 {len(eligible)} 项零件重新生成 2D 工程图（0 Token）？{skip_note}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._dispatch_redraw_only_targets(eligible)

    def _run_single_redraw_only(self):
        if not self.current_task_id or self.current_task_id not in self.task_map:
            return
        if not self._ensure_sw_mode_ready_for_build():
            return
        if not self._has_drawing_export_enabled():
            QMessageBox.information(
                self,
                "未启用工程图输出格式",
                "当前未勾选任何 2D 工程图输出格式（.SLDDRW / .PDF / .DWG），请先在输出设置中至少启用一项。",
            )
            return
        t = self.task_map[self.current_task_id]
        if (
            t.get_spec() is None
            or is_task_non_part(t)
            or not t.part_path
            or not os.path.isfile(t.part_path)
        ):
            QMessageBox.information(
                self,
                "提示",
                "当前零件缺少规格 JSON 或硬盘上的 .SLDPRT 文件，无法仅重出工程图。",
            )
            return
        if is_qa_passed(t.qa_status):
            ans = QMessageBox.question(
                self,
                "重出工程图确认",
                f"{t.drawing_number or t.task_id} 已通过质检 ({t.qa_status})，确定复用已有 3D 重新生成工程图？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._dispatch_redraw_only_targets([t], high_priority=True)

    def _update_sw_status_tooltip(self):
        mode = self.cfg.sw_execution_mode
        if mode == "disabled":
            self.btn_sw_status.setToolTip(
                "当前为「仅识图与工艺模式（免 SW / 不连接）」，不启动或连接本机 SolidWorks。\n"
                "点击打开【系统设置 -> SolidWorks 建模机与输出】切换执行模式。"
            )
            return
        if mode == "remote":
            target = (self.cfg.sw_remote_url or "").strip() or "未配置地址"
            self.btn_sw_status.setToolTip(
                f"当前通过局域网 HTTP 派发至远程 SW 建模机：{target}\n"
                "点击测试远程建模机连通性（若未配置地址则打开设置）。"
            )
            return
        pool_hint = ""
        if self._sw_target_workers > 1:
            if self._sw_aux_fallback:
                pool_hint = f"\n并发池：单实例回退 ({self._sw_ready_workers}/{self._sw_target_workers})"
            else:
                pool_hint = f"\n并发池：{self._sw_ready_workers}/{self._sw_target_workers} 实例就绪"
        if self.cfg.sw_headless_mode:
            policy_label = SW_LAUNCH_POLICIES.get(self.cfg.sw_launch_policy, self.cfg.sw_launch_policy)
            self.btn_sw_status.setToolTip(
                f"SolidWorks 无头静默模式已启用（策略：{policy_label}）{pool_hint}\n"
                "点击重新检测并连接 SolidWorks"
            )
        else:
            self.btn_sw_status.setToolTip(f"点击重新检测并连接 SolidWorks{pool_hint}")

    def _refresh_sw_status_display(self):
        mode = self.cfg.sw_execution_mode
        if mode == "disabled":
            self.btn_sw_status.setText("仅识图与工艺 (免SW)")
            self._update_sw_status_tooltip()
            return
        if mode == "remote":
            base = getattr(self, "_sw_conn_msg", "") or ""
            if not base or "远程" not in base:
                target = (self.cfg.sw_remote_url or "").strip() or "未配置地址"
                base = f"远程 SW 建模机: {target}"
            self.btn_sw_status.setText(base)
            self._update_sw_status_tooltip()
            return
        base = getattr(self, "_sw_conn_msg", "") or self._initial_sw_status_text()
        display_msg = f"{base} [无头]" if (self.cfg.sw_headless_mode and "无头" not in base) else base
        if self._sw_state is True and self._sw_target_workers > 1:
            if self._sw_aux_fallback:
                display_msg += f" [单实例回退 {self._sw_ready_workers}/{self._sw_target_workers}]"
            else:
                display_msg += f" [并发 {self._sw_ready_workers}/{self._sw_target_workers} 实例]"
        self.btn_sw_status.setText(display_msg)
        self._update_sw_status_tooltip()

    def _on_sw_pool_status_changed(self, ready_count: int, target_count: int, fallback_active: bool):
        if self._closing or not shiboken6.isValid(self):
            return
        self._sw_ready_workers = max(0, int(ready_count))
        self._sw_target_workers = max(1, int(target_count))
        self._sw_aux_fallback = bool(fallback_active)
        self._refresh_sw_status_display()

    def _on_sw_usage(self, tid: str, usage: object):
        if self._closing or not shiboken6.isValid(self):
            return
        if not isinstance(usage, TokenUsageStats) or not usage.has_usage():
            return
        t = self.task_map.get(tid)
        if t is None:
            return
        t.record_usage(usage)
        self._refresh_token_stats()
        if self.current_task_id == tid:
            self._show_task_details(t)
        self._schedule_save_state()

    def _on_sw_skipped(self, tid: str, reason: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._clear_job_running("sw", tid, tick=False)
        self._qa_repair_pending_build.discard(tid)
        self._active_rework_kinds.pop(tid, None)
        t = self.task_map.get(tid)
        if not t:
            self._tick_running_progress()
            return
        t.sw_status = SW_STATUS_SKIPPED
        t.qa_status = SW_STATUS_SKIPPED
        t.rework_pending = False
        if reason:
            t.notes = reason
        self._refresh_task_row(tid, persist=False)
        self._schedule_save_state()
        self.log(f"[SW跳过] {t.drawing_number}: {reason}")
        self._record_batch_progress("skip")
        self._tick_running_progress()

    def _on_sw_connection_changed(self, ok: bool, msg: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._sw_state = ok
        self._sw_conn_msg = msg
        if ok:
            self._sw_target_workers = max(1, int(self.cfg.sw_parallel_workers))
            ready_fn = getattr(self.sw_worker, "ready_worker_count", None)
            if callable(ready_fn):
                try:
                    self._sw_ready_workers = max(1, int(ready_fn()))
                except (TypeError, ValueError):
                    self._sw_ready_workers = 1
            else:
                self._sw_ready_workers = 1
        else:
            self._sw_ready_workers = 0
            self._sw_aux_fallback = False
        self._refresh_sw_status_display()
        dot_color = self._theme_palette.sw_ok if ok else self._theme_palette.sw_err
        self.btn_sw_status.setIcon(make_icon("dot", dot_color, size=14))
        self.btn_sw_status.setProperty("swState", "ok" if ok else "err")
        self.btn_sw_status.style().unpolish(self.btn_sw_status)
        self.btn_sw_status.style().polish(self.btn_sw_status)
        self.log(self.btn_sw_status.text())

    def _on_sw_started(self, tid: str):
        if self._closing or not shiboken6.isValid(self):
            return
        if tid in self.task_map:
            self.task_map[tid].sw_status = "建模中..."
            self._refresh_task_row(tid, persist=False)
            self._schedule_save_state()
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
        self._clear_job_running("sw", tid, tick=False)
        self._active_patch_builds.discard(tid)
        t = self.task_map.get(tid)
        if not t:
            self._tick_running_progress()
            return
        t.sw_status = "完成"
        t.rework_pending = False
        is_drawing_only = bool(getattr(out, "drawing_only", False))
        if is_drawing_only:
            if out.part_path:
                t.part_path = out.part_path
            t.drawing_path = out.drawing_path
            t.pdf_path = out.pdf_path
            t.dwg_path = out.dwg_path
            t.preview_drw_path = out.preview_drw_path
            if out.calculated_mass_kg > 0.0 or not (t.calculated_mass_kg and t.calculated_mass_kg > 0.0):
                t.calculated_mass_kg = out.calculated_mass_kg
                if t.bom_weight_kg and t.bom_weight_kg > 0:
                    t.mass_diff_pct = round(
                        (out.calculated_mass_kg - t.bom_weight_kg) / t.bom_weight_kg * 100.0, 1
                    )
            if out.features:
                t.notes = f"特征: {', '.join(out.features)}"
            if is_qa_failed(t.qa_status):
                t.qa_status = "待复检"
                t.qa_last_issues = ""
        else:
            t.part_path = out.part_path
            t.step_path = out.step_path
            t.drawing_path = out.drawing_path
            t.pdf_path = out.pdf_path
            t.dwg_path = out.dwg_path
            t.preview_3d_path = out.preview_3d_path
            t.preview_3d_back_path = str(getattr(out, "preview_3d_back_path", "") or "")
            t.preview_drw_path = out.preview_drw_path
            t.failed_boss_count = int(getattr(out, "failed_boss_count", 0) or 0)
            t.failed_cut_count = int(getattr(out, "failed_cut_count", 0) or 0)
            t.unconsumed_sketch_count = int(getattr(out, "unconsumed_sketch_count", 0) or 0)
            t.calculated_mass_kg = out.calculated_mass_kg
            if t.bom_weight_kg and t.bom_weight_kg > 0:
                t.mass_diff_pct = round((out.calculated_mass_kg - t.bom_weight_kg) / t.bom_weight_kg * 100.0, 1)
            t.notes = f"特征: {', '.join(out.features)}"
        if final_script:
            t.custom_script = final_script
        upd_spec_json = str(getattr(out, "updated_spec_json", "") or "")
        if upd_spec_json:
            t.spec_json = upd_spec_json
        if bool(getattr(out, "patched_incremental", False)):
            self._awaiting_patch_qa.add(tid)
        rw_kind = self._active_rework_kinds.pop(tid, "")
        if not rw_kind and bool(getattr(out, "patched_incremental", False)):
            rw_kind = "patch_3d"
        if rw_kind:
            t.rework_awaiting_qa = True
            t.rework_last_kind = rw_kind
        self._refresh_task_row(tid, refresh_fs=True)
        self._save_task_sidecar_if_enabled(t)
        exported_labels = [
            lbl for lbl, p in (
                (".SLDPRT", t.part_path if is_drawing_only else out.part_path),
                (".STEP", t.step_path if is_drawing_only else out.step_path),
                (".SLDDRW", out.drawing_path),
                (".pdf", out.pdf_path),
                (".dwg", out.dwg_path),
            ) if p
        ]
        if is_drawing_only:
            self.log(f"[2D重出完成] {t.drawing_number} {t.part_name} -> {' / '.join(exported_labels)}")
        else:
            self.log(f"[SW完成] {t.drawing_number} {t.part_name} -> {' / '.join(exported_labels)} (实际3D重 {out.calculated_mass_kg:.3f} kg)")

        if self.cfg.export_progress_xlsx:
            self._schedule_excel_export()

        qa_dispatched = False
        if (
            self.cfg.auto_qa_after_sw
            and self.cfg.ai_engine != "antigravity_bridge"
            and not self._queues_cancelled
            and t.image_path
        ):
            if not (t.preview_drw_path and os.path.exists(t.preview_drw_path)):
                self.log(f"[视觉质检跳过] {t.drawing_number}: 未生成工程图预览 PNG，已跳过自动视觉质检。")
            elif (
                not self._is_cli_engine_cancelled()
                and self._check_engine_ready(interactive=False)
            ):
                self._dispatch_qa([t], interactive=False)
                qa_dispatched = True
        if not qa_dispatched and (
            "自愈纠错" in t.qa_status or "重出2D" in t.qa_status or "局部补修" in t.qa_status
        ):
            t.qa_status = "待复检" if "局部补修" in t.qa_status else (
                f"未通过({t.qa_score})" if t.qa_score is not None else "未质检"
            )
            self._refresh_task_row(tid)
        self._record_batch_progress("ok")
        self._tick_running_progress()

    def _on_sw_failed(self, tid: str, err: str):
        if self._closing or not shiboken6.isValid(self):
            return
        self._clear_job_running("sw", tid, tick=False)
        self._qa_repair_pending_build.discard(tid)
        was_active_patch = tid in self._active_patch_builds
        self._active_patch_builds.discard(tid)
        rw_kind = self._active_rework_kinds.pop(tid, "")
        t = self.task_map.get(tid)
        if not t:
            self._tick_running_progress()
            return
        if is_quota_exhausted_error(err):
            t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
            t.rework_pending = False
            if "自愈纠错" in t.qa_status or "重出2D" in t.qa_status or "局部补修" in t.qa_status:
                t.qa_status = self._restore_prior_qa_status(t)
            self._refresh_task_row(tid)
            self._schedule_save_state()
            self._handle_quota_exhausted("SW建模脚本", t, err)
            self._tick_running_progress()
            return
        if was_active_patch and tid in self._patch_backups:
            backup = self._patch_backups.get(tid)
            if backup is not None:
                ok, failed_files = restore_task_patch_backup(t, backup)
                if not ok:
                    self._awaiting_patch_qa.discard(tid)
                    self.log(
                        f"[局部补修失败回滚未完成] {t.drawing_number or tid}: 文件无法写入，已保留备份以便手动重试：{'; '.join(failed_files)}"
                    )
                    self._record_batch_progress("fail")
                    self._tick_running_progress()
                    return
                self._clear_patch_backup(tid)
            rw_fail_cnt = record_task_rework_failure(
                t,
                kind="patch_rollback",
                qa_score=t.qa_score,
                qa_3d_score=t.qa_3d_score,
                qa_2d_score=t.qa_2d_score,
                model=t.ai_model_used,
                summary=f"返工建模失败: {err[:140]}",
            )
            self._refresh_task_row(tid, refresh_fs=True)
            if self.current_task_id == tid:
                self._show_task_details(t)
            self._schedule_save_state()
            self._save_task_sidecar_if_enabled(t)
            self.log(f"[返工仍未通过 #{rw_fail_cnt}] {t.drawing_number or tid}: 局部补修失败已回滚")
            self.log(f"[局部补修失败自动回滚] {t.drawing_number or tid}: {err}")
            self._record_batch_progress("fail")
            self._tick_running_progress()
            return
        t.sw_status = "失败"
        t.rework_pending = False
        if "自愈纠错" in t.qa_status or "重出2D" in t.qa_status:
            t.qa_status = f"未通过({t.qa_score})" if t.qa_score is not None else "未质检"
        t.notes = err[:180]
        if was_active_patch or rw_kind:
            rw_fail_cnt = record_task_rework_failure(
                t,
                kind="patch_rollback" if was_active_patch else "sw_fail",
                qa_score=t.qa_score,
                qa_3d_score=t.qa_3d_score,
                qa_2d_score=t.qa_2d_score,
                model=t.ai_model_used,
                summary=f"返工建模失败: {err[:140]}",
            )
            self.log(f"[返工仍未通过 #{rw_fail_cnt}] {t.drawing_number or tid}: 返工建模失败")
        self._refresh_task_row(tid)
        self._save_task_sidecar_if_enabled(t)
        self.log(f"[SW失败] {t.drawing_number}: {err}")
        self._record_batch_progress("fail")
        self._tick_running_progress()

    def _is_any_queue_paused(self) -> bool:
        sw_paused = (
            callable(getattr(self.sw_worker, "is_builds_paused", None))
            and bool(self.sw_worker.is_builds_paused())
        )
        return self._run_queue.is_paused() or sw_paused

    def _estimate_task_complexity_and_tier(
        self,
        task: Optional[TaskRecord],
        stage: str,
        *,
        repair_feedback: str = "",
        probe_image: bool = False,
    ) -> Tuple[Optional[int], str]:
        if task is None:
            return None, ""
        try:
            if stage == "script":
                spec = task.get_spec()
                if spec is not None:
                    eng = self.cfg.ai_engine
                    dec = route_model_for_script(
                        eng,
                        self.cfg.timeout_ms,
                        spec=spec,
                        vector_summary=task.vector_summary,
                        image_path=task.image_path,
                    )
                    configured_script_model = {
                        "antigravity_cli": self.cfg.agy_script_model or self.cfg.agy_model,
                        "gemini_api": self.cfg.gemini_model,
                        "openai_api": self.cfg.openai_script_model or self.cfg.openai_model,
                        "codex_cli": self.cfg.codex_script_model or self.cfg.codex_model,
                    }.get(self.cfg.ai_engine, "")
                    tier_lbl = (
                        format_auto_tier_label(dec.tier, dec.model)
                        if is_auto_model(configured_script_model)
                        else ""
                    )
                    return dec.score, tier_lbl
            raw_hint = self.bom_data.get(normalize_drawing_no(task.drawing_number))
            bom_hint: Dict[str, Any] = dict(raw_hint) if isinstance(raw_hint, dict) else {}
            if task.drawing_number and not bom_hint.get("drawing_number"):
                bom_hint["drawing_number"] = task.drawing_number
            if task.part_name and not bom_hint.get("part_name"):
                bom_hint["part_name"] = task.part_name
            if task.material and not bom_hint.get("material"):
                bom_hint["material"] = task.material
            if task.bom_weight_kg and not bom_hint.get("weight_kg"):
                bom_hint["weight_kg"] = task.bom_weight_kg
            dec = route_model_for_analyze(
                self.cfg.ai_engine,
                self.cfg.timeout_ms,
                image_path=task.image_path,
                bom_hint=bom_hint,
                vector_summary=task.vector_summary,
                repair_feedback=repair_feedback,
                previous_spec=task.get_spec() if repair_feedback else None,
                probe_image=probe_image,
            )
            configured_model = {
                "antigravity_cli": self.cfg.agy_model,
                "gemini_api": self.cfg.gemini_model,
                "openai_api": self.cfg.openai_model,
                "codex_cli": self.cfg.codex_model,
            }.get(self.cfg.ai_engine, "")
            tier_lbl = format_auto_tier_label(dec.tier, dec.model) if is_auto_model(configured_model) else ""
            return dec.score, tier_lbl
        except Exception as exc:
            logger.debug("Complexity estimation skipped for %s: %s", task.task_id, exc)
            return None, ""

    def _build_queue_snapshot(self) -> Tuple[List[QueueEntryView], bool]:
        running: List[QueueEntryView] = []
        queued: List[QueueEntryView] = []
        for entry in self._run_queue.snapshot():
            if entry.state == "running":
                running.append(entry)
            else:
                queued.append(entry)

        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)):
            try:
                sw_rows = self.sw_worker.list_queue_snapshot()
            except Exception as exc:
                logger.debug("Failed reading SW queue snapshot: %s", exc)
                sw_rows = []
            for row in sw_rows:
                tid = str(row.get("task_id") or "")
                t_obj = self.task_map.get(tid)
                dno = str(row.get("drawing_number") or (t_obj.drawing_number if t_obj else tid))
                pname = str(row.get("part_name") or (t_obj.part_name if t_obj else ""))
                sgrp = str(row.get("source_group") or (t_obj.source_group if t_obj else ""))
                repair_mode = str(row.get("repair_mode") or "")
                detail = "重出2D" if repair_mode == "reannotate_2d" else "常规"
                score, tier_lbl = self._estimate_task_complexity_and_tier(t_obj, "script")
                view = QueueEntryView(
                    kind="sw",
                    task_id=tid,
                    drawing_number=dno,
                    part_name=pname,
                    source_group=sgrp,
                    state="running" if row.get("state") == "running" else "queued",
                    priority=int(row.get("priority") or 30),
                    complexity_score=score,
                    tier_label=tier_lbl,
                    detail=detail,
                )
                if view.state == "running":
                    running.append(view)
                else:
                    queued.append(view)

        return running + queued, self._is_any_queue_paused()

    def _refresh_queue_ui(self) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        entries, paused = self._build_queue_snapshot()
        running_cnt = sum(1 for e in entries if e.state == "running")
        waiting_cnt = sum(1 for e in entries if e.state == "queued")
        has_any = running_cnt > 0 or waiting_cnt > 0

        if hasattr(self, "btn_queue_mgr") and shiboken6.isValid(self.btn_queue_mgr):
            if not has_any:
                lbl = "任务队列"
            elif paused:
                lbl = f"任务队列 [已暂停·等{waiting_cnt}]"
            else:
                lbl = f"任务队列 (运行{running_cnt}·等{waiting_cnt})"
            if self.btn_queue_mgr.text() != lbl:
                self.btn_queue_mgr.setText(lbl)

        if hasattr(self, "btn_pause_queue") and shiboken6.isValid(self.btn_pause_queue):
            self.btn_pause_queue.setEnabled(has_any or paused)
            p_lbl = "继续队列" if paused else "暂停队列"
            if self.btn_pause_queue.text() != p_lbl:
                self.btn_pause_queue.setText(p_lbl)
                p = self._theme_palette
                pq_icon = "play" if paused else "pause"
                self.btn_pause_queue.setIcon(make_icon(pq_icon, p.text_secondary, disabled_color=p.text_disabled, size=14))

        if self._queue_dialog is not None and shiboken6.isValid(self._queue_dialog) and self._queue_dialog.isVisible():
            self._queue_dialog.refresh_queue()
        if hasattr(self, "btn_analyze_batch") and shiboken6.isValid(self.btn_analyze_batch):
            _stage_lbl, stage_flags, _cnt = self._compute_active_stage_state()
            self._refresh_toolbar_stage_indicators(stage_flags)
        self._refresh_active_filter_button()

    def _open_task_queue_dialog(self) -> None:
        if self._queue_dialog is None or not shiboken6.isValid(self._queue_dialog):
            dlg = TaskQueueDialog(
                snapshot_provider=self._build_queue_snapshot,
                palette=self._theme_palette,
                parent=self,
            )
            dlg.pause_toggled.connect(self._toggle_queue_pause)
            dlg.promote_requested.connect(self._promote_queue_items)
            dlg.move_requested.connect(self._move_queue_item)
            dlg.remove_requested.connect(self._remove_queue_items)
            dlg.sort_complexity_requested.connect(self._sort_queue_by_complexity)
            dlg.clear_waiting_requested.connect(self._clear_waiting_queues)
            dlg.stop_all_requested.connect(lambda: self._stop_queues())
            dlg.locate_task_requested.connect(self._locate_task_by_id)
            self._queue_dialog = dlg
        self._queue_dialog.refresh_queue()
        self._queue_dialog.show()
        self._queue_dialog.raise_()
        self._queue_dialog.activateWindow()

    def _toggle_queue_pause(self) -> None:
        should_pause = not self._is_any_queue_paused()
        if should_pause:
            self._run_queue.pause()
            if callable(getattr(self.sw_worker, "pause_builds", None)):
                self.sw_worker.pause_builds()
            self.log("[队列控制] 已暂停所有等待队列派发（当前运行中的任务将继续完成）。")
        else:
            self._run_queue.resume()
            if callable(getattr(self.sw_worker, "resume_builds", None)):
                self.sw_worker.resume_builds()
            self._drain_run_queue()
            self.log("[队列控制] 已恢复任务队列派发。")
        self._refresh_stop_button_state()

    def _promote_queue_items(self, items: List[Tuple[str, str]]) -> None:
        promoted = 0
        for kind, tid in reversed(items):
            if kind in ("ai", "qa"):
                if self._run_queue.promote(kind, tid):
                    promoted += 1
            elif kind == "sw" and callable(getattr(self.sw_worker, "promote_pending_build", None)):
                if self.sw_worker.promote_pending_build(tid):
                    promoted += 1
        if promoted:
            self.log(f"[队列控制] 已将 {promoted} 项等待任务置顶优先。")
        self._refresh_queue_ui()

    def _move_queue_item(self, kind: str, tid: str, delta: int) -> None:
        moved = False
        if kind in ("ai", "qa"):
            moved = self._run_queue.move(kind, tid, delta)
        elif kind == "sw" and callable(getattr(self.sw_worker, "move_pending_build", None)):
            moved = bool(self.sw_worker.move_pending_build(tid, delta))
        if moved:
            self._refresh_queue_ui()

    def _remember_prior_qa_status(self, t: TaskRecord, status: Optional[str] = None) -> None:
        raw = t.qa_status if status is None else status
        cand = (raw or "").strip()
        if cand and not any(k in cand for k in ("排队", "质检中", "等待AGY", "自愈纠错", "重出2D")):
            prev_map = getattr(self, "_qa_prev_status", None)
            if isinstance(prev_map, dict):
                prev_map[t.task_id] = cand

    def _restore_prior_qa_status(self, t: TaskRecord, prev_status: str = "") -> str:
        if t.qa_status == "通过(人工)" or "[人工复核] 已手动标记通过。" in (t.qa_summary or ""):
            return "通过(人工)"
        prev_map = getattr(self, "_qa_prev_status", None)
        saved = prev_map.pop(t.task_id, "") if isinstance(prev_map, dict) else ""
        for raw in (prev_status, saved):
            cand = (raw or "").strip()
            if cand and not any(k in cand for k in ("排队", "质检中", "等待AGY", "自愈纠错", "重出2D")):
                return cand
        if t.qa_score is not None or t.qa_3d_score is not None:
            probe = t.model_copy(update={"qa_status": "已评估"})
            evaluated = evaluate_task_qa_acceptance(
                probe,
                mode=self.cfg.qa_acceptance_mode,
                threshold=self.cfg.qa_pass_score_threshold,
            )
            if evaluated is not None:
                return evaluated[1]
        if t.qa_score is not None:
            return f"通过({t.qa_score})" if t.qa_score >= self.cfg.qa_pass_score_threshold else f"未通过({t.qa_score})"
        return "未质检"

    def _restore_task_status_for_removed_queue_item(self, kind: str, tid: str, payload: Any = None) -> None:
        t = self.task_map.get(tid)
        if t is None:
            return
        if kind == "ai":
            if not self._rollback_reanalyze_snapshot(t):
                if not _restore_prior_complete_status_if_valid(t):
                    t.analyze_status = "待识图"
            if t.rework_pending or "自愈纠错" in (t.qa_status or ""):
                t.rework_pending = False
                self._qa_repair_pending_build.discard(tid)
                t.qa_status = self._restore_prior_qa_status(t)
        elif kind == "sw":
            t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
            if "重出2D" in (t.qa_status or "") or "自愈纠错" in (t.qa_status or ""):
                t.qa_status = self._restore_prior_qa_status(t)
        elif kind == "qa":
            prev_qa = payload.get("prev_qa_status", "") if isinstance(payload, dict) else ""
            t.qa_status = self._restore_prior_qa_status(t, str(prev_qa or ""))
        self._refresh_task_row(tid, persist=False)

    def _remove_queue_items(self, items: List[Tuple[str, str]]) -> None:
        removed = 0
        for kind, tid in items:
            did_remove = False
            removed_payload: Any = None
            if kind in ("ai", "qa"):
                removed_payload = self._run_queue.remove_pending(kind, tid)
                did_remove = removed_payload is not None
            elif kind == "sw" and callable(getattr(self.sw_worker, "remove_pending_build", None)):
                did_remove = bool(self.sw_worker.remove_pending_build(tid))
            if did_remove:
                removed += 1
                self._restore_task_status_for_removed_queue_item(kind, tid, removed_payload)
        if removed:
            self._schedule_save_state()
            self.log(f"[队列控制] 已从等待队列移出 {removed} 项任务并恢复原状态。")
        self._refresh_stop_button_state()

    def _sort_queue_by_complexity(self, ascending: bool = True) -> None:
        def _run_key(slot):
            score = slot.complexity_score
            if score is None:
                score_est, _lbl = self._estimate_task_complexity_and_tier(self.task_map.get(slot.task_id), "analyze")
                score = score_est if score_est is not None else 50
            return (score, slot.enqueued_at)

        ai_sorted = self._run_queue.sort_pending(_run_key, reverse=not ascending)
        sw_sorted = 0
        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)) and callable(
            getattr(self.sw_worker, "reorder_pending_builds", None)
        ):
            sw_pending = [r for r in self.sw_worker.list_queue_snapshot() if r.get("state") == "queued"]
            scored_sw: List[Tuple[int, int, str]] = []
            for idx, row in enumerate(sw_pending):
                tid = str(row.get("task_id") or "")
                sc, _lbl = self._estimate_task_complexity_and_tier(self.task_map.get(tid), "script")
                scored_sw.append((sc if sc is not None else 50, idx, tid))
            scored_sw.sort(key=lambda x: (x[0], x[1]), reverse=not ascending)
            sw_sorted = int(self.sw_worker.reorder_pending_builds([x[2] for x in scored_sw]))
        direction = "由简到难" if ascending else "由难到简"
        self.log(f"[队列控制] 已按复杂度{direction}排序（AI/质检 {ai_sorted} 项，SW建模 {sw_sorted} 项）。")
        self._refresh_queue_ui()

    def _clear_waiting_queues(self) -> None:
        removed_run = self._run_queue.clear_pending()
        for kind, tid, payload in removed_run:
            self._restore_task_status_for_removed_queue_item(kind, tid, payload)
        removed_sw: List[str] = []
        if callable(getattr(self.sw_worker, "clear_pending_builds_only", None)):
            removed_sw = list(self.sw_worker.clear_pending_builds_only())
            for tid in removed_sw:
                self._restore_task_status_for_removed_queue_item("sw", tid)
        total = len(removed_run) + len(removed_sw)
        if total:
            self._schedule_save_state()
            self.log(f"[队列控制] 已清空 {total} 项等待排队任务（运行中的任务未受影响）。")
        self._refresh_stop_button_state()

    def _find_pending_queue_items_for_tasks(self, task_ids: Set[str]) -> List[Tuple[str, str]]:
        items: List[Tuple[str, str]] = []
        for entry in self._run_queue.snapshot():
            if entry.state == "queued" and entry.task_id in task_ids:
                items.append((entry.kind, entry.task_id))
        if callable(getattr(self.sw_worker, "list_queue_snapshot", None)):
            for row in self.sw_worker.list_queue_snapshot():
                tid = str(row.get("task_id") or "")
                if row.get("state") == "queued" and tid in task_ids:
                    items.append(("sw", tid))
        return items

    def _enqueue_selected_priority(self, tasks: List[TaskRecord]) -> None:
        to_ai: List[TaskRecord] = []
        to_sw: List[TaskRecord] = []
        for t in tasks:
            if is_task_non_part(t):
                continue
            if not is_task_analyzed_complete(t) and t.image_path and os.path.exists(t.image_path):
                to_ai.append(t)
            elif t.get_spec() is not None:
                to_sw.append(t)
        if to_ai and self._check_engine_ready():
            self._queues_cancelled = False
            self._quota_breaker_tripped = False
            self._quota_paused_banner = ""
            self._reset_project_cancel_for_new_run()
            batch_cancel = self._project_cancel_event
            if batch_cancel not in self._batch_cancel_events:
                self._batch_cancel_events.append(batch_cancel)
            for t in reversed(to_ai):
                if self._run_queue.is_active("ai", t.task_id):
                    continue
                was_pending = self._run_queue.is_pending("ai", t.task_id)
                score, tier_lbl = self._estimate_task_complexity_and_tier(t, "analyze")
                added = self._run_queue.enqueue(
                    "ai",
                    t.task_id,
                    {
                        "cancel_event": batch_cancel,
                        "repair_feedback": "",
                        "force_auto_build": False,
                        "previous_spec": None,
                        "previous_script": "",
                    },
                    priority=0,
                    front=True,
                    drawing_number=t.drawing_number,
                    part_name=t.part_name,
                    source_group=t.source_group,
                    complexity_score=score,
                    tier_label=tier_lbl,
                    detail="置顶优先",
                )
                if not added and not was_pending:
                    continue
                if added:
                    self._snapshot_task_if_recoverable(t)
                    self._active_rework_kinds.pop(t.task_id, None)
                    t.rework_awaiting_qa = False
                    t.rework_last_kind = ""
                    t.analyze_status = "排队中"
                    self._refresh_task_row(t.task_id, persist=False)
            self._drain_run_queue()
        if to_sw:
            self._dispatch_sw(to_sw, high_priority=True)
        self._refresh_stop_button_state()
        self._schedule_save_state()

    def _stop_queues(self, reason: Optional[str] = None, *, preserve_quota_banner: bool = False):
        self._queues_cancelled = True
        self._batch_cancelled_by_user = True
        if not preserve_quota_banner:
            self._quota_paused_banner = ""
        self._qa_repair_pending_build.clear()
        self._run_queue.clear_all()
        self._live_runnable_ids.clear()
        self._runnable_queue_keys.clear()
        self._pending_import_batches.clear()
        self._pending_import_scanned_dirs.clear()
        self._pending_import_extra_modified.clear()
        self._current_import_scanned_dirs.clear()
        if self._import_worker is not None:
            self._import_worker.cancel()
        if self._archive_worker is not None:
            self._archive_worker.cancel()
        self.sw_worker.clear_pending_builds()
        self._project_cancel_event.set()
        for ev in self._batch_cancel_events:
            ev.set()
        self._batch_cancel_events.clear()
        for r in list(self._active_runnables):
            if not shiboken6.isValid(r):
                self._release_runnable(r, tick=False)
                continue
            try:
                if self.thread_pool.tryTake(r):
                    self._release_runnable(r, tick=False)
            except RuntimeError:
                self._release_runnable(r, tick=False)
        self.thread_pool.clear()
        AntigravityCLIAgent.cancel_for_event(self._project_cancel_event, blocking=False)
        CodexCLIAgent.cancel_for_event(self._project_cancel_event, blocking=False)
        active_sw_tid = (
            self.sw_worker.active_build_task_id()
            if callable(getattr(self.sw_worker, "active_build_task_id", None))
            else None
        )
        if active_sw_tid and active_sw_tid in self._active_rework_kinds:
            self._active_rework_kinds = {active_sw_tid: self._active_rework_kinds[active_sw_tid]}
        else:
            self._active_rework_kinds.clear()
        self._running_jobs = {
            k: v
            for k, v in self._running_jobs.items()
            if k[0] == "sw" and active_sw_tid and k[1] == active_sw_tid
        }
        for t in self.tasks:
            t.rework_pending = False
            if any(k in t.analyze_status for k in ("排队", "识图中", "生成脚本", "等待AGY")):
                if not self._rollback_reanalyze_snapshot(t):
                    if not _restore_prior_complete_status_if_valid(t):
                        t.analyze_status = "待识图"
            if t.sw_status == "排队中":
                t.sw_status = "完成" if has_completed_sw_artifacts(t) else "待建模"
            if any(k in t.qa_status for k in ("排队", "质检中", "等待AGY", "自愈纠错", "重出2D")):
                t.qa_status = self._restore_prior_qa_status(t)
        prev_upd = self.tbl.updatesEnabled()
        prev_blk = self.tbl.blockSignals(True)
        self.tbl.setUpdatesEnabled(False)
        try:
            self._rebuild_table()
        finally:
            self.tbl.blockSignals(prev_blk)
            self.tbl.setUpdatesEnabled(prev_upd)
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
        if (
            self.cfg.output_layout_mode == "sidecar"
            and self._active_package is None
            and self.current_task_id
            and self.current_task_id in self.task_map
        ):
            t = self.task_map[self.current_task_id]
            if t.source_path:
                comp_dir = resolve_companion_layout(t.source_path).companion_dir
                if comp_dir.is_dir():
                    self._open_path_external(str(comp_dir), "伴生输出文件夹")
                    return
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
        old_sw_mode = self.cfg.sw_execution_mode
        old_sw_remote_url = self.cfg.sw_remote_url
        old_sw_remote_token = self.cfg.sw_remote_token
        old_sw_headless = self.cfg.sw_headless_mode
        old_sw_policy = self.cfg.sw_launch_policy
        old_sw_parallel = self.cfg.sw_parallel_workers
        old_include_prerelease = self.cfg.include_prerelease_updates
        old_qa_mode = self.cfg.qa_acceptance_mode
        old_qa_threshold = self.cfg.qa_pass_score_threshold
        cfg_copy = dataclasses.replace(self.cfg)
        dlg = SettingsDialog(cfg_copy, self, palette=self._theme_palette)
        if 0 <= tab_index < dlg.tabs.count():
            dlg.tabs.setCurrentIndex(tab_index)
        if dlg.exec():
            if self._active_package is not None:
                pkg_root_str = str(self._active_package.root)
                edited_out = (cfg_copy.output_dir or "").strip()
                if edited_out and os.path.normcase(os.path.abspath(edited_out)) != os.path.normcase(os.path.abspath(pkg_root_str)):
                    cfg_copy.standalone_output_dir = edited_out
                if cfg_copy.parts_output_dir.strip():
                    cfg_copy.standalone_parts_output_dir = cfg_copy.parts_output_dir.strip()
                if cfg_copy.drawings_output_dir.strip():
                    cfg_copy.standalone_drawings_output_dir = cfg_copy.drawings_output_dir.strip()
                if not cfg_copy.use_type_subfolders:
                    cfg_copy.standalone_use_type_subfolders = False
                cfg_copy.active_package_path = pkg_root_str
                cfg_copy.output_dir = pkg_root_str
                cfg_copy.use_type_subfolders = True
                cfg_copy.parts_output_dir = ""
                cfg_copy.drawings_output_dir = ""
                if self.embedded_in_shell:
                    cfg_copy.save_preserving_shell_session()
                else:
                    cfg_copy.save()
                self._active_package.max_backups = cfg_copy.max_db_backups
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
            self._refresh_project_mode_ui(refresh_panel=(self.cfg.theme == old_theme))
            self._sw_target_workers = max(1, int(self.cfg.sw_parallel_workers))
            self._refresh_sw_status_display()
            self._sync_shared_sw_config_to_shell()
            if self.cfg.theme != old_theme:
                self._apply_theme(self.cfg.theme, save=False)
            sw_remote_changed = (
                self.cfg.sw_execution_mode != old_sw_mode
                or self.cfg.sw_remote_url != old_sw_remote_url
                or self.cfg.sw_remote_token != old_sw_remote_token
            )
            if sw_remote_changed:
                if self.cfg.sw_execution_mode == "remote":
                    self.sw_worker.enqueue_check_connection()
                    self.log(f"已切换为远程 SW 建模机模式（{self.cfg.sw_remote_url}），正在检测连通性...")
                elif self.cfg.sw_execution_mode == "disabled":
                    self.log("已切换为仅识图与工艺模式（免 SW / 不连接）。")
                else:
                    self.log("已切换为本机 SolidWorks（按需连接）模式。")
            elif self.cfg.sw_execution_mode == "local" and (
                self.cfg.sw_headless_mode != old_sw_headless
                or self.cfg.sw_launch_policy != old_sw_policy
            ):
                self.sw_worker.enqueue_check_connection()
                self.log(
                    f"SolidWorks 模式已更新（无头={'开' if self.cfg.sw_headless_mode else '关'}，"
                    f"策略={self.cfg.sw_launch_policy}），正在重新连接检测..."
                )
            if self.cfg.sw_parallel_workers != old_sw_parallel:
                self.log(
                    f"SolidWorks 并发建模实例数已更新：{old_sw_parallel} -> {self.cfg.sw_parallel_workers}"
                )
            if self.cfg.include_prerelease_updates != old_include_prerelease:
                self._latest_update_info = None
                self.btn_version.setText(f"v{APP_VERSION}")
                self.btn_version.setIcon(QIcon())
                self.btn_version.setProperty("hasUpdate", "false")
                self.btn_version.style().unpolish(self.btn_version)
                self.btn_version.style().polish(self.btn_version)
            self._sync_qa_acceptance_mode_actions()
            if (
                self.cfg.qa_acceptance_mode != old_qa_mode
                or self.cfg.qa_pass_score_threshold != old_qa_threshold
            ):
                changed, total_passed, total_failed = self._re_evaluate_qa_statuses_for_acceptance_mode()
                self.log(
                    f"[验收口径] 设置更新后已重算（{QA_ACCEPTANCE_MODES.get(self.cfg.qa_acceptance_mode, self.cfg.qa_acceptance_mode)}，"
                    f"及格线 {self.cfg.qa_pass_score_threshold}）| 变更 {changed} 项，通过 {total_passed} / 未通过 {total_failed}（0 Token）"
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
        self._update_thread = UpdateCheckThread(
            http_proxy=self.cfg.http_proxy,
            include_prereleases=self.cfg.include_prerelease_updates,
            parent=self,
        )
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
        dlg.restart_requested.connect(lambda: QTimer.singleShot(0, self._shutdown_for_update))
        dlg.exec()

    def _shutdown_for_update(self):
        if self._closing:
            return
        self.log("正在退出以应用最新版本更新...")
        self.close()
        QApplication.quit()

    def save_and_prepare_close(self) -> bool:
        """Stop timers/jobs, cancel only this project's work, and flush persistence safely."""
        self._closing = True
        self._package_scope_generation += 1
        self._qa_repair_pending_build.clear()
        self._awaiting_patch_qa.clear()
        self._active_patch_builds.clear()
        self._active_rework_kinds.clear()
        for bk in list(self._patch_backups.values()):
            cleanup_task_patch_backup(bk)
        self._patch_backups.clear()
        self._run_queue.clear_all()
        self._live_runnable_ids.clear()
        self._runnable_queue_keys.clear()
        if self._queue_dialog is not None and shiboken6.isValid(self._queue_dialog):
            self._queue_dialog.close()
            self._queue_dialog.deleteLater()
            self._queue_dialog = None
        self.bridge_timer.stop()
        self.activity_timer.stop()
        if hasattr(self, "_preview_debounce_timer"):
            self._preview_debounce_timer.stop()
        if hasattr(self, "_deferred_ui_refresh_timer"):
            self._deferred_ui_refresh_timer.stop()
        self._deferred_ui_refresh_fs = False
        if not self.embedded_in_shell:
            ImageViewerWidget.shutdown_preview_pool(timeout_ms=1500)
        if hasattr(self, "_save_state_timer"):
            self._save_state_timer.stop()
        if hasattr(self, "_excel_export_timer"):
            self._excel_export_timer.stop()
        self._pending_import_batches.clear()
        self._pending_import_scanned_dirs.clear()
        self._pending_import_extra_modified.clear()
        self._current_import_tasks.clear()
        self._current_import_scanned_dirs.clear()
        self._current_import_extra_modified.clear()
        if self._import_worker is not None:
            worker = self._import_worker
            self._import_worker = None
            if not worker.shutdown(3000):
                _retire_qthread(worker)
        self._shutdown_archive_worker(timeout_ms=3000)
        if self._update_thread is not None:
            upd_thread = self._update_thread
            self._update_thread = None
            if upd_thread.isRunning():
                if not upd_thread.wait(1500):
                    _retire_qthread(upd_thread)
        self._project_cancel_event.set()
        for ev in self._batch_cancel_events:
            ev.set()
        self._batch_cancel_events.clear()
        self.thread_pool.clear()
        if self.embedded_in_shell or self._uses_shared_sw_worker:
            AntigravityCLIAgent.cancel_for_event(self._project_cancel_event, blocking=True)
            CodexCLIAgent.cancel_for_event(self._project_cancel_event, blocking=True)
        else:
            AntigravityCLIAgent.cancel_all_running()
            CodexCLIAgent.cancel_all_running()
        if self.thread_pool.waitForDone(3000):
            self._active_runnables.clear()
        self._save_state()
        if self._active_package is not None:
            try:
                self._active_package.close()
            except Exception:
                pass
            self._active_package = None
        if not self.embedded_in_shell and self._sw_remote_server is not None:
            try:
                self._sw_remote_server.stop(timeout=4.0)
            except Exception as exc:
                logger.warning("Failed stopping standalone remote SW modeling server: %s", exc)
            self._sw_remote_server = None
        if self._uses_shared_sw_worker and self._sw_proxy is not None:
            self._sw_proxy.cancel_project()
            self._sw_proxy.detach()
        else:
            sw_shutdown = self.sw_worker.shutdown
            if len(inspect.signature(sw_shutdown).parameters) >= 1:
                sw_stopped = sw_shutdown(4000)
            else:
                sw_stopped = sw_shutdown()
            if sw_stopped is False:
                _retire_qthread(self.sw_worker)
        with self._excel_export_lock:
            self._excel_pending_snapshot = None
            need_final_excel = bool(self._excel_dirty and self.cfg.export_progress_xlsx)
            excel_th = self._excel_export_thread
        if excel_th is not None and excel_th.is_alive():
            excel_th.join(timeout=2.0)
        with self._excel_export_lock:
            need_final_excel = bool(
                (need_final_excel or self._excel_dirty) and self.cfg.export_progress_xlsx
            )
            if need_final_excel:
                self._excel_export_seq += 1
                final_seq = self._excel_export_seq
                self._excel_dirty = False
            else:
                final_seq = 0
        if need_final_excel:
            xlsx = str(Path(self.cfg.output_dir) / "建模与出图进度表.xlsx")
            with self._excel_commit_lock:
                try:
                    export_progress_excel(self.tasks, xlsx)
                    self._excel_committed_seq = final_seq
                except Exception as exc:
                    logger.warning("Final Excel progress export on close failed: %s", exc)
        if self.quote_workbench is not None:
            try:
                self.quote_workbench.shutdown_workers()
            except Exception as exc:
                logger.warning("Failed shutting down embedded quote workbench on close: %s", exc)
        if self._tray_icon is not None:
            try:
                if shiboken6.isValid(self._tray_icon):
                    self._tray_icon.hide()
                    self._tray_icon.deleteLater()
            except Exception:
                pass
            self._tray_icon = None
        return True

    def close_for_shell(self) -> bool:
        """Close this embedded project tab without stopping shared SW worker or preview pool."""
        ok = self.save_and_prepare_close()
        if ok:
            self.deleteLater()
        return ok

    def closeEvent(self, event):
        self.save_and_prepare_close()
        super().closeEvent(event)
