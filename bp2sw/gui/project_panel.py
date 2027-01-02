"""Collapsible DEVONthink-style left project navigation panel and shared task-filter helpers."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import shiboken6
from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..config import canonicalize_path
from ..project_store import (
    EXCLUDED_ARTIFACTS_SUBDIR,
    EXCLUDED_MANIFEST_NAME,
    EXCLUDED_SOURCES_SUBDIR,
    EquipmentProjectPackage,
    ProjectStoreError,
    is_project_package_dir,
)
from ..schemas import (
    TaskRecord,
    is_qa_failed,
    is_task_non_part,
    task_has_completed_sw_artifacts,
    task_is_sw_complete,
)
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_NODE_DATA_ROLE = Qt.ItemDataRole.UserRole
_ICON_KEY_ROLE = Qt.ItemDataRole.UserRole + 1
_UNGROUPED_KEY = "__ungrouped__"
_MAX_FILE_COUNT_SCAN = 5000


def task_has_recoverable_completed_spec(
    task: TaskRecord,
    *,
    require_custom_script: bool = False,
) -> bool:
    """Return True when task holds a valid non-unreadable spec.

    When `require_custom_script=True` (used for Step-2 quota/error recovery), a
    `custom_script` spec without generated Python code is treated as incomplete.
    When `require_custom_script=False` (default, deferred-script mode), a valid
    `custom_script` spec is recoverable because the script is generated on demand.
    """
    spec = task.get_spec()
    if spec is None:
        return False
    if (spec.drawing_number or "").strip().upper().startswith("UNREADABLE"):
        return False
    if require_custom_script and spec.category == "custom_script" and not (task.custom_script or "").strip():
        return False
    return True


def task_is_analyzed_complete(task: TaskRecord) -> bool:
    """Return True when a task already has a complete, usable blueprint recognition result."""
    if task.md5_state == "modified" or "MD5变化" in task.analyze_status:
        return False
    if not task_has_recoverable_completed_spec(task):
        return False
    return (
        "完成" in task.analyze_status
        or "已核对" in task.analyze_status
        or "已缓存" in task.analyze_status
    )


def task_is_md5_modified(task: TaskRecord) -> bool:
    """Return True when a task's source file MD5 changed compared to its cached spec."""
    return task.md5_state == "modified" or "MD5变化" in task.analyze_status


def task_needs_review(task: TaskRecord) -> bool:
    """Return True when a task has warnings, failures, or failed inspection needing user review."""
    return (
        "待复核" in task.analyze_status
        or "失败" in task.analyze_status
        or "失败" in task.sw_status
        or is_qa_failed(task.qa_status)
    )


def task_matches_panel_filter(
    task: TaskRecord,
    filter_kind: str,
    filter_value: str,
    *,
    has_valid_spec: Optional[Callable[[TaskRecord], bool]] = None,
    duplicate_task_ids: Optional[Set[str]] = None,
) -> bool:
    """Evaluate whether `task` matches a ProjectExplorerPanel `(filter_kind, filter_value)` selection."""
    kind = filter_kind or "all"
    val = filter_value or ""
    if kind == "all":
        return True
    if kind == "status":
        if val == "todo_ai":
            return not task_is_analyzed_complete(task) and not is_task_non_part(task)
        if val == "todo_sw":
            spec_ok = has_valid_spec(task) if has_valid_spec is not None else (task.get_spec() is not None)
            if not spec_ok:
                return False
            if is_task_non_part(task) or "跳过" in (task.sw_status or ""):
                return False
            return not task_is_sw_complete(task)
        if val == "done_sw":
            return task_is_sw_complete(task)
        if val == "md5_modified":
            return task_is_md5_modified(task)
        if val == "needs_review":
            return task_needs_review(task)
        if val == "non_part":
            return is_task_non_part(task)
        if val == "duplicate":
            return bool(duplicate_task_ids and task.task_id in duplicate_task_ids)
        return True
    if kind == "group":
        grp = task.effective_group()
        target = "" if val == _UNGROUPED_KEY else val
        return grp == target
    if kind == "tag":
        return bool(val) and (val in task.tags)
    if kind == "folder":
        src = (task.source_path or task.image_path or "").strip()
        if not src or not val:
            return False
        try:
            parent_canon = canonicalize_path(Path(src).parent)
            val_canon = canonicalize_path(val)
        except (OSError, ValueError):
            return False
        if not parent_canon or not val_canon:
            return False
        return os.path.normcase(parent_canon) == os.path.normcase(val_canon)
    return True


def _count_non_hidden_files(
    dir_path: Path,
    max_entries: int = _MAX_FILE_COUNT_SCAN,
    *,
    exclude_names: Optional[Set[str]] = None,
) -> Tuple[int, bool]:
    """Count non-hidden files under `dir_path` iteratively without following symlinks."""
    if not dir_path.is_dir():
        return 0, False
    excl_low = {n.lower() for n in exclude_names} if exclude_names else set()
    count = 0
    stack: List[Path] = [dir_path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    name = entry.name
                    if not name or name.startswith(".") or name.lower() == "desktop.ini":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            if excl_low and name.lower() in excl_low:
                                continue
                            count += 1
                            if count >= max_entries:
                                return max_entries, True
                    except OSError:
                        continue
        except OSError:
            continue
    return count, False


def _compute_fs_snapshot(
    active_package: Optional[EquipmentProjectPackage],
    recent_packages: Sequence[str],
) -> Tuple[
    List[Tuple[str, str, str, str]],
    Dict[str, List[Tuple[str, str, str, str]]],
    int,
    List[str],
]:
    """Compute package subdir counts, nested excluded subdirs, backup count, and valid other recent packages."""
    cached_subdirs: List[Tuple[str, str, str, str]] = []
    nested_subdirs: Dict[str, List[Tuple[str, str, str, str]]] = {}
    backup_cnt = 0
    if active_package is not None:
        subdir_specs: Tuple[Tuple[Path, str, str], ...] = (
            (active_package.sources_dir, "00_原始图纸_Sources", "folder"),
            (active_package.bom_dir, "00_BOM", "drawing"),
            (active_package.parts_dir, "01_零件_Parts", "cube"),
            (active_package.drawings_dir, "03_工程图_Drawings", "blueprint"),
            (active_package.cost_dir, "04_工艺与报价_Cost", "folder"),
        )
        for sub_path, sub_label, ico_name in subdir_specs:
            cnt, truncated = _count_non_hidden_files(sub_path)
            cnt_str = f"{cnt}+" if truncated else str(cnt)
            cached_subdirs.append((str(sub_path), sub_label, ico_name, cnt_str))
        if active_package.excluded_dir.is_dir():
            ex_path_str = str(active_package.excluded_dir)
            ex_cnt, ex_truncated = _count_non_hidden_files(
                active_package.excluded_dir,
                exclude_names={EXCLUDED_MANIFEST_NAME},
            )
            ex_cnt_str = f"{ex_cnt}+" if ex_truncated else str(ex_cnt)
            cached_subdirs.append(
                (
                    ex_path_str,
                    active_package.excluded_dir.name,
                    "ban",
                    ex_cnt_str,
                )
            )
            ex_children: List[Tuple[str, str, str, str]] = []
            for child_path, child_label, child_ico in (
                (active_package.excluded_sources_dir, EXCLUDED_SOURCES_SUBDIR, "folder"),
                (active_package.excluded_artifacts_dir, EXCLUDED_ARTIFACTS_SUBDIR, "cube"),
            ):
                if child_path.is_dir():
                    c_cnt, c_trunc = _count_non_hidden_files(child_path)
                    c_str = f"{c_cnt}+" if c_trunc else str(c_cnt)
                    ex_children.append((str(child_path), child_label, child_ico, c_str))
            if ex_children:
                nested_subdirs[ex_path_str] = ex_children
        if active_package.trash_dir.is_dir():
            t_cnt, t_truncated = _count_non_hidden_files(active_package.trash_dir)
            t_cnt_str = f"{t_cnt}+" if t_truncated else str(t_cnt)
            cached_subdirs.append(
                (
                    str(active_package.trash_dir),
                    active_package.trash_dir.name,
                    "trash",
                    t_cnt_str,
                )
            )
        if active_package.quarantine_dir.is_dir():
            q_cnt, q_truncated = _count_non_hidden_files(active_package.quarantine_dir)
            q_cnt_str = f"{q_cnt}+" if q_truncated else str(q_cnt)
            cached_subdirs.append(
                (
                    str(active_package.quarantine_dir),
                    active_package.quarantine_dir.name,
                    "ban",
                    q_cnt_str,
                )
            )
        try:
            backup_cnt = len(active_package.list_backups())
        except (ProjectStoreError, OSError):
            backup_cnt = 0

    active_canon = canonicalize_path(active_package.root) if active_package is not None else ""
    active_norm = os.path.normcase(active_canon) if active_canon else ""
    other_recent: List[str] = []
    seen_recent: Set[str] = set()
    for raw in recent_packages:
        if not isinstance(raw, str):
            continue
        canon = canonicalize_path(raw)
        if not canon:
            continue
        try:
            key = os.path.normcase(canon)
            if key == active_norm or key in seen_recent:
                continue
            if not is_project_package_dir(Path(canon)):
                continue
        except (OSError, ValueError):
            continue
        seen_recent.add(key)
        other_recent.append(canon)

    return cached_subdirs, nested_subdirs, backup_cnt, other_recent


class ProjectExplorerPanel(QWidget):
    """Left workspace card + smart view/group/package-directory/recent-package navigation tree."""

    filter_changed = Signal(str, str)
    wizard_requested = Signal()
    import_requested = Signal()
    import_folder_requested = Signal()
    open_path_requested = Signal(str, str)
    open_recent_package_requested = Signal(str)
    pack_to_package_requested = Signal()
    backup_now_requested = Signal()
    switch_to_folder_mode_requested = Signal()
    open_file_manager_requested = Signal(int)
    create_folder_requested = Signal(str)
    rename_folder_requested = Signal(str)
    move_folder_requested = Signal(str)
    trash_folder_requested = Signal(str)
    _fs_scan_finished = Signal(int, object, object, object, int, object)

    def __init__(
        self,
        *,
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._syncing: bool = False
        self._is_package_mode: bool = False
        self._active_pkg_root: str = ""
        self._active_pkg_backup_dir: str = ""
        self._active_filter: Tuple[str, str] = ("all", "")
        self._fs_cache_key: Optional[Tuple[str, Tuple[str, ...]]] = None
        self._expected_async_fs_key: Optional[Tuple[str, Tuple[str, ...]]] = None
        self._cached_subdir_counts: List[Tuple[str, str, str, str]] = []
        self._cached_nested_subdirs: Dict[str, List[Tuple[str, str, str, str]]] = {}
        self._cached_backup_count: int = 0
        self._cached_other_recent: List[str] = []
        self._last_tree_signature: Optional[Tuple[object, ...]] = None
        self._fs_scan_lock = threading.Lock()
        self._fs_scan_running: bool = False
        self._fs_scan_seq: int = 0
        self._last_async_fs_monotonic: float = 0.0

        self.setMinimumWidth(210)
        self._build_ui()
        self._fs_scan_finished.connect(
            self._on_async_fs_scan_finished,
            Qt.ConnectionType.QueuedConnection,
        )
        self.apply_theme(self._palette)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # 1. Top Workspace Card
        self.project_card = QFrame()
        self.project_card.setObjectName("projectCard")
        card_v = QVBoxLayout(self.project_card)
        card_v.setContentsMargins(10, 8, 10, 8)
        card_v.setSpacing(5)

        self._mode_pill_row = QWidget()
        pill_row = QHBoxLayout(self._mode_pill_row)
        pill_row.setContentsMargins(0, 0, 0, 0)
        pill_row.setSpacing(6)
        self.lbl_mode_pill = QLabel("临时/目录模式")
        self.lbl_mode_pill.setObjectName("modePill")
        self.lbl_mode_pill.setProperty("mode", "folder")
        pill_row.addWidget(self.lbl_mode_pill)
        pill_row.addStretch(1)
        card_v.addWidget(self._mode_pill_row)

        self.lbl_project_name = QLabel("临时工作区")
        self.lbl_project_name.setObjectName("projectCardTitle")
        self.lbl_project_name.setWordWrap(True)
        card_v.addWidget(self.lbl_project_name)

        self.lbl_storage_rule = QLabel("原图保留原地 · 不复制原图")
        self.lbl_storage_rule.setObjectName("storageHintLabel")
        self.lbl_storage_rule.setWordWrap(True)
        card_v.addWidget(self.lbl_storage_rule)

        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        panel_import_menu = QMenu(self)
        act_imp_folder = panel_import_menu.addAction("导入文件夹...")
        act_imp_folder.triggered.connect(self.import_folder_requested.emit)
        act_imp_files = panel_import_menu.addAction("导入文件...")
        act_imp_files.triggered.connect(self.import_requested.emit)

        self.btn_panel_import = QToolButton()
        self.btn_panel_import.setText("临时导入")
        self.btn_panel_import.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_panel_import.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_panel_import.setIconSize(QSize(14, 14))
        self.btn_panel_import.setFixedHeight(28)
        self.btn_panel_import.setMenu(panel_import_menu)
        self.btn_panel_import.clicked.connect(self.import_folder_requested.emit)

        self.btn_panel_wizard = QPushButton("向导")
        self.btn_panel_wizard.setIconSize(QSize(14, 14))
        self.btn_panel_wizard.setFixedHeight(28)
        self.btn_panel_wizard.setToolTip("打开工作区与导入向导 (Ctrl+N)")
        self.btn_panel_wizard.clicked.connect(self.wizard_requested.emit)

        act_row.addWidget(self.btn_panel_import, stretch=1)
        act_row.addWidget(self.btn_panel_wizard)
        card_v.addLayout(act_row)

        root.addWidget(self.project_card)

        # 2. Navigation Tree
        self.tree = QTreeWidget()
        self.tree.setObjectName("projectTree")
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(1)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setIndentation(14)
        self.tree.setIconSize(QSize(14, 14))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.itemSelectionChanged.connect(self._on_tree_selection_changed)
        self.tree.itemDoubleClicked.connect(self._on_tree_item_double_clicked)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        root.addWidget(self.tree, stretch=1)

        # 3. Bottom Footer Actions
        self.pkg_footer = QWidget()
        pkg_f_row = QHBoxLayout(self.pkg_footer)
        pkg_f_row.setContentsMargins(0, 0, 0, 0)
        pkg_f_row.setSpacing(6)
        self.btn_open_pkg_dir = QPushButton("打开包目录")
        self.btn_open_pkg_dir.setFixedHeight(28)
        self.btn_open_pkg_dir.setIconSize(QSize(14, 14))
        self.btn_open_pkg_dir.clicked.connect(self._on_open_pkg_dir_clicked)
        self.btn_backup_now = QPushButton("备份数据库")
        self.btn_backup_now.setFixedHeight(28)
        self.btn_backup_now.setIconSize(QSize(14, 14))
        self.btn_backup_now.clicked.connect(self.backup_now_requested.emit)
        pkg_f_row.addWidget(self.btn_open_pkg_dir, stretch=1)
        pkg_f_row.addWidget(self.btn_backup_now, stretch=1)
        self.pkg_footer.setVisible(False)
        root.addWidget(self.pkg_footer)

        self.temp_footer = QWidget()
        tmp_f_row = QHBoxLayout(self.temp_footer)
        tmp_f_row.setContentsMargins(0, 0, 0, 0)
        tmp_f_row.setSpacing(6)
        self.btn_pack_to_pkg = QPushButton("打包为项目包 (.bp2sw)...")
        self.btn_pack_to_pkg.setObjectName("primaryBtn")
        self.btn_pack_to_pkg.setFixedHeight(30)
        self.btn_pack_to_pkg.setIconSize(QSize(14, 14))
        self.btn_pack_to_pkg.clicked.connect(self.pack_to_package_requested.emit)
        tmp_f_row.addWidget(self.btn_pack_to_pkg)
        self.temp_footer.setVisible(True)
        root.addWidget(self.temp_footer)

    def set_mode_pill_visible(self, visible: bool) -> None:
        """Show or hide the mode pill row (hidden when host window already displays a mode banner)."""
        self._mode_pill_row.setVisible(bool(visible))

    def _repolish(self, widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _make_section_item(self, title: str, section_id: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem([title])
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        font = QFont(item.font(0))
        font.setBold(True)
        item.setFont(0, font)
        item.setData(0, _NODE_DATA_ROLE, ("section", section_id))
        return item

    def _make_child_item(
        self,
        parent: QTreeWidgetItem,
        text: str,
        node_kind: str,
        payload: object,
        *,
        icon_name: str = "",
        tooltip: str = "",
    ) -> QTreeWidgetItem:
        item = QTreeWidgetItem([text])
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item.setData(0, _NODE_DATA_ROLE, (node_kind, payload))
        if icon_name:
            item.setData(0, _ICON_KEY_ROLE, icon_name)
            item.setIcon(
                0,
                make_icon(
                    icon_name,
                    self._palette.text_secondary,
                    disabled_color=self._palette.text_disabled,
                    size=14,
                ),
            )
        if tooltip:
            item.setToolTip(0, tooltip)
        parent.addChild(item)
        return item

    def request_async_fs_refresh(
        self,
        active_package: Optional[EquipmentProjectPackage],
        recent_packages: Sequence[str],
        *,
        throttle_s: float = 3.0,
    ) -> bool:
        """Scan package subdir/backup/recent counts off the GUI thread (throttled)."""
        pkg_root = str(active_package.root) if active_package is not None else ""
        recent_tuple = tuple(str(r) for r in recent_packages)
        fs_key = (pkg_root, recent_tuple)
        now = time.monotonic()

        with self._fs_scan_lock:
            if (
                self._fs_cache_key == fs_key
                and throttle_s > 0.0
                and (now - self._last_async_fs_monotonic) < throttle_s
            ):
                return False
            if self._fs_scan_running and self._expected_async_fs_key == fs_key:
                return False
            self._fs_scan_seq += 1
            seq = self._fs_scan_seq
            self._fs_scan_running = True
            self._expected_async_fs_key = fs_key
            self._last_async_fs_monotonic = now

        def _worker() -> None:
            try:
                subdirs, nested, backup_cnt, other_recent = _compute_fs_snapshot(
                    active_package,
                    recent_tuple,
                )
            except Exception:
                with self._fs_scan_lock:
                    if self._fs_scan_seq == seq:
                        self._fs_scan_running = False
                return
            if shiboken6.isValid(self):
                try:
                    self._fs_scan_finished.emit(seq, fs_key, subdirs, nested, backup_cnt, other_recent)
                    return
                except RuntimeError:
                    pass
            with self._fs_scan_lock:
                if self._fs_scan_seq == seq:
                    self._fs_scan_running = False

        th = threading.Thread(target=_worker, name="ProjectPanelFsScan", daemon=True)
        th.start()
        return True

    def _on_async_fs_scan_finished(
        self,
        seq: int,
        fs_key: object,
        subdirs: object,
        nested_subdirs: object,
        backup_cnt: int,
        other_recent: object,
    ) -> None:
        with self._fs_scan_lock:
            is_latest = seq == self._fs_scan_seq
            if is_latest:
                self._fs_scan_running = False
            expected_key = self._expected_async_fs_key
        if not shiboken6.isValid(self):
            return
        if not is_latest or fs_key != expected_key:
            return
        if not isinstance(fs_key, tuple) or fs_key[0] != self._active_pkg_root:
            return

        new_subdirs = list(subdirs) if isinstance(subdirs, list) else []
        new_nested = dict(nested_subdirs) if isinstance(nested_subdirs, dict) else {}
        new_recent = list(other_recent) if isinstance(other_recent, list) else []
        changed = (
            new_subdirs != self._cached_subdir_counts
            or new_nested != self._cached_nested_subdirs
            or int(backup_cnt) != self._cached_backup_count
            or new_recent != self._cached_other_recent
            or self._fs_cache_key != fs_key
        )
        self._cached_subdir_counts = new_subdirs
        self._cached_nested_subdirs = new_nested
        self._cached_backup_count = int(backup_cnt)
        self._cached_other_recent = new_recent
        self._fs_cache_key = fs_key
        if changed:
            self._sync_fs_tree_sections()

    def _sync_fs_tree_sections(self) -> None:
        """Update only `pkg_dirs` and `recent` tree sections in place without disturbing filter selection."""
        self._last_tree_signature = None
        self._syncing = True
        self.tree.blockSignals(True)
        try:
            sec_dirs: Optional[QTreeWidgetItem] = None
            sec_recent: Optional[QTreeWidgetItem] = None
            for i in range(self.tree.topLevelItemCount()):
                top = self.tree.topLevelItem(i)
                data = top.data(0, _NODE_DATA_ROLE)
                if isinstance(data, tuple) and len(data) == 2 and data[0] == "section":
                    if data[1] == "pkg_dirs":
                        sec_dirs = top
                    elif data[1] == "recent":
                        sec_recent = top

            if self._is_package_mode and self._active_pkg_root:
                if sec_dirs is None:
                    sec_dirs = self._make_section_item("项目包目录（双击打开）", "pkg_dirs")
                    if sec_recent is not None:
                        idx_r = self.tree.indexOfTopLevelItem(sec_recent)
                        self.tree.insertTopLevelItem(idx_r, sec_dirs)
                    else:
                        self.tree.addTopLevelItem(sec_dirs)
                sec_dirs.takeChildren()
                for sub_path_str, sub_label, ico_name, cnt_str in self._cached_subdir_counts:
                    dir_item = self._make_child_item(
                        sec_dirs,
                        f"{sub_label} ({cnt_str})",
                        "dir",
                        (sub_path_str, sub_label),
                        icon_name=ico_name,
                        tooltip=sub_path_str,
                    )
                    nested_children = self._cached_nested_subdirs.get(sub_path_str)
                    if nested_children:
                        for c_path, c_label, c_ico, c_cnt in nested_children:
                            self._make_child_item(
                                dir_item,
                                f"{c_label} ({c_cnt})",
                                "dir",
                                (c_path, c_label),
                                icon_name=c_ico,
                                tooltip=c_path,
                            )
                        dir_item.setExpanded(False)
                if self._active_pkg_backup_dir:
                    self._make_child_item(
                        sec_dirs,
                        f"数据库备份 (.bp2sw_backups · {self._cached_backup_count})",
                        "dir",
                        (self._active_pkg_backup_dir, "项目数据库备份目录"),
                        icon_name="database",
                        tooltip=self._active_pkg_backup_dir,
                    )
                sec_dirs.setExpanded(True)
            elif sec_dirs is not None:
                idx_d = self.tree.indexOfTopLevelItem(sec_dirs)
                if idx_d >= 0:
                    self.tree.takeTopLevelItem(idx_d)

            if self._cached_other_recent:
                if sec_recent is None:
                    sec_recent = self._make_section_item("最近项目包（双击切换）", "recent")
                    self.tree.addTopLevelItem(sec_recent)
                sec_recent.takeChildren()
                for pkg_p in self._cached_other_recent:
                    p_obj = Path(pkg_p)
                    self._make_child_item(
                        sec_recent,
                        p_obj.name,
                        "recent",
                        pkg_p,
                        icon_name="package",
                        tooltip=pkg_p,
                    )
                sec_recent.setExpanded(True)
            elif sec_recent is not None:
                idx_r = self.tree.indexOfTopLevelItem(sec_recent)
                if idx_r >= 0:
                    self.tree.takeTopLevelItem(idx_r)
        finally:
            self.tree.blockSignals(False)
            self._syncing = False

    def refresh_state(
        self,
        *,
        active_package: Optional[EquipmentProjectPackage],
        tasks: Sequence[TaskRecord],
        recent_packages: Sequence[str],
        output_dir: str,
        active_filter: Tuple[str, str] = ("all", ""),
        has_valid_spec: Optional[Callable[[TaskRecord], bool]] = None,
        duplicate_task_ids: Optional[Set[str]] = None,
        refresh_fs: bool = True,
        async_fs: bool = False,
    ) -> Tuple[str, str]:
        """Rebuild workspace summary card and navigation tree; return effective active filter."""
        is_pkg = active_package is not None
        self._is_package_mode = is_pkg
        self._active_pkg_root = str(active_package.root) if active_package is not None else ""
        self._active_pkg_backup_dir = str(active_package.backup_dir) if active_package is not None else ""

        mode_val = "package" if is_pkg else "folder"
        if self.lbl_mode_pill.property("mode") != mode_val:
            self.lbl_mode_pill.setText("项目包模式" if is_pkg else "临时/目录模式")
            self.lbl_mode_pill.setProperty("mode", mode_val)
            self._repolish(self.lbl_mode_pill)

        pkg_name = active_package.root.name if active_package is not None else ""
        output_dir_tip = output_dir or "临时/目录模式"
        if is_pkg and active_package is not None:
            self.lbl_project_name.setText(pkg_name)
            self.lbl_project_name.setToolTip(self._active_pkg_root)
            self.lbl_storage_rule.setText("导入自动归档至包内 Sources")
            self.btn_panel_import.setText("归档导入")
            self.btn_panel_import.setToolTip(
                f"导入图纸并自动复制归档到 {pkg_name}\\00_原始图纸_Sources\\"
            )
        else:
            self.lbl_project_name.setText("临时工作区")
            self.lbl_project_name.setToolTip(output_dir_tip)
            self.lbl_storage_rule.setText("原图保留原地 · 不复制原图")
            self.btn_panel_import.setText("临时导入")
            self.btn_panel_import.setToolTip("临时导入图纸（原图保留在原目录不复制）")

        self.pkg_footer.setVisible(is_pkg)
        self.temp_footer.setVisible(not is_pkg)

        spec_checker = has_valid_spec or (lambda t: t.get_spec() is not None)
        total_cnt = len(tasks)
        todo_ai_cnt = 0
        todo_sw_cnt = 0
        done_sw_cnt = 0
        md5_mod_cnt = 0
        review_cnt = 0
        non_part_cnt = 0
        dup_cnt = (
            sum(1 for t in tasks if t.task_id in duplicate_task_ids)
            if duplicate_task_ids
            else 0
        )
        for t in tasks:
            np_flag = is_task_non_part(t)
            if np_flag:
                non_part_cnt += 1
            if not task_is_analyzed_complete(t) and not np_flag:
                todo_ai_cnt += 1
            sw_done = task_is_sw_complete(t)
            if sw_done:
                done_sw_cnt += 1
            elif spec_checker(t) and not np_flag and "跳过" not in (t.sw_status or ""):
                todo_sw_cnt += 1
            if task_is_md5_modified(t):
                md5_mod_cnt += 1
            if task_needs_review(t):
                review_cnt += 1

        fs_key = (self._active_pkg_root, tuple(str(r) for r in recent_packages))
        if refresh_fs or self._fs_cache_key != fs_key:
            if async_fs:
                self.request_async_fs_refresh(active_package, recent_packages)
            else:
                cached_subdirs, nested_subdirs, backup_cnt, other_recent = _compute_fs_snapshot(
                    active_package,
                    recent_packages,
                )
                self._cached_subdir_counts = cached_subdirs
                self._cached_nested_subdirs = nested_subdirs
                self._cached_backup_count = backup_cnt
                self._cached_other_recent = other_recent
                self._fs_cache_key = fs_key
                with self._fs_scan_lock:
                    self._fs_scan_seq += 1
                    self._fs_scan_running = False
                    self._expected_async_fs_key = fs_key
                    self._last_async_fs_monotonic = time.monotonic()

        smart_counts = (
            total_cnt,
            todo_ai_cnt,
            todo_sw_cnt,
            done_sw_cnt,
            md5_mod_cnt,
            review_cnt,
            non_part_cnt,
            dup_cnt,
        )
        smart_defs: Tuple[Tuple[str, Tuple[str, str], str], ...] = (
            (f"全部图纸 ({total_cnt})", ("all", ""), "blueprint"),
            (f"待识图 ({todo_ai_cnt})", ("status", "todo_ai"), "scan"),
            (f"待建模 ({todo_sw_cnt})", ("status", "todo_sw"), "cube"),
            (f"已完工 ({done_sw_cnt})", ("status", "done_sw"), "check"),
            (f"MD5 有变动 ({md5_mod_cnt})", ("status", "md5_modified"), "clock"),
            (f"待复核 / 异常 ({review_cnt})", ("status", "needs_review"), "shield-check"),
            (f"非零件图已跳过 ({non_part_cnt})", ("status", "non_part"), "ban"),
            (f"疑似重复图纸 ({dup_cnt})", ("status", "duplicate"), "copy"),
        )

        # Precompute group / folder / tag structures for signature diffing
        group_counts: Dict[str, int] = {}
        ungrouped_cnt = 0
        for t in tasks:
            grp = t.effective_group()
            if grp:
                group_counts[grp] = group_counts.get(grp, 0) + 1
            else:
                ungrouped_cnt += 1

        ordered_folders: List[Tuple[str, str, int]] = []
        if group_counts:
            group_items_sig: Tuple[object, ...] = (
                "groups",
                tuple((grp, group_counts[grp]) for grp in sorted(group_counts.keys())),
                ungrouped_cnt,
            )
        elif tasks:
            folder_counts: Dict[str, Tuple[str, int]] = {}
            for t in tasks:
                src = (t.source_path or t.image_path or "").strip()
                if not src:
                    continue
                try:
                    canon_dir = canonicalize_path(Path(src).parent)
                except (OSError, ValueError):
                    continue
                if not canon_dir:
                    continue
                norm_dir = os.path.normcase(canon_dir)
                prev = folder_counts.get(norm_dir)
                if prev is None:
                    folder_counts[norm_dir] = (canon_dir, 1)
                else:
                    folder_counts[norm_dir] = (prev[0], prev[1] + 1)
            if folder_counts:
                ordered = sorted(
                    folder_counts.items(),
                    key=lambda kv: ((Path(kv[1][0]).name or kv[1][0]).lower(), kv[0]),
                )
                ordered_folders = [(norm_dir, disp_dir, cnt) for norm_dir, (disp_dir, cnt) in ordered]
                group_items_sig = ("folders", tuple(ordered_folders))
            else:
                group_items_sig = ("empty",)
        else:
            group_items_sig = ("empty",)

        tag_counts: Dict[str, int] = {}
        for t in tasks:
            for tag_name in t.tags:
                cleaned_tag = (tag_name or "").strip()
                if cleaned_tag:
                    tag_counts[cleaned_tag] = tag_counts.get(cleaned_tag, 0) + 1
        ordered_tags: List[Tuple[str, int]] = sorted(tag_counts.items())
        tag_items_sig: Tuple[Tuple[str, int], ...] = tuple(ordered_tags)

        valid_filters: Set[Tuple[str, str]] = {flt for _lbl, flt, _ico in smart_defs}
        if group_counts:
            for grp in group_counts:
                valid_filters.add(("group", grp))
            if ungrouped_cnt > 0:
                valid_filters.add(("group", _UNGROUPED_KEY))
        elif ordered_folders:
            for norm_dir, _disp_dir, _cnt in ordered_folders:
                valid_filters.add(("folder", norm_dir))
        for tag_name, _cnt in ordered_tags:
            valid_filters.add(("tag", tag_name))

        lookup_filter = active_filter
        if active_filter[0] == "folder" and active_filter[1]:
            canon_flt = canonicalize_path(active_filter[1])
            if canon_flt:
                lookup_filter = ("folder", os.path.normcase(canon_flt))
        effective_filter = lookup_filter if lookup_filter in valid_filters else ("all", "")

        tree_sig: Tuple[object, ...] = (
            is_pkg,
            pkg_name,
            self._active_pkg_root,
            output_dir_tip,
            smart_counts,
            group_items_sig,
            tag_items_sig,
            tuple(self._cached_subdir_counts),
            tuple((k, tuple(v)) for k, v in sorted(self._cached_nested_subdirs.items())),
            self._cached_backup_count,
            tuple(self._cached_other_recent),
            effective_filter,
        )
        if tree_sig == self._last_tree_signature and self.tree.topLevelItemCount() > 0:
            self._active_filter = effective_filter
            return self._active_filter

        filter_items: Dict[Tuple[str, str], QTreeWidgetItem] = {}

        self._syncing = True
        self.tree.blockSignals(True)
        try:
            self.tree.clear()

            # Section 1: Smart Views
            sec_smart = self._make_section_item("智能视图", "smart")
            self.tree.addTopLevelItem(sec_smart)
            for label, flt, ico_name in smart_defs:
                it = self._make_child_item(sec_smart, label, "filter", flt, icon_name=ico_name)
                filter_items[flt] = it
            sec_smart.setExpanded(True)

            # Section 2: Source Groups / Custom Groups / Folders
            sec_groups = self._make_section_item("来源分组 / 自定义分组", "groups")
            self.tree.addTopLevelItem(sec_groups)
            if group_counts:
                for grp in sorted(group_counts.keys()):
                    flt = ("group", grp)
                    it = self._make_child_item(
                        sec_groups,
                        f"{grp} ({group_counts[grp]})",
                        "filter",
                        flt,
                        icon_name="folder",
                        tooltip=f"分组：{grp}",
                    )
                    filter_items[flt] = it
                if ungrouped_cnt > 0:
                    flt = ("group", _UNGROUPED_KEY)
                    it = self._make_child_item(
                        sec_groups,
                        f"未分组原图 ({ungrouped_cnt})",
                        "filter",
                        flt,
                        icon_name="folder",
                    )
                    filter_items[flt] = it
            elif ordered_folders:
                for norm_dir, disp_dir, cnt in ordered_folders:
                    base_name = Path(disp_dir).name or disp_dir
                    flt = ("folder", norm_dir)
                    it = self._make_child_item(
                        sec_groups,
                        f"{base_name} ({cnt})",
                        "filter",
                        flt,
                        icon_name="folder-open",
                        tooltip=disp_dir,
                    )
                    filter_items[flt] = it
            else:
                empty_grp = QTreeWidgetItem(["暂无图纸分组"])
                empty_grp.setFlags(Qt.ItemFlag.NoItemFlags)
                sec_groups.addChild(empty_grp)
            sec_groups.setExpanded(True)

            # Section 2.5: DEVONthink-style Document Tags (shown when any task has tags)
            if ordered_tags:
                sec_tags = self._make_section_item("文档标记 / 标签", "tags")
                self.tree.addTopLevelItem(sec_tags)
                for tag_name, tag_cnt in ordered_tags:
                    flt = ("tag", tag_name)
                    it = self._make_child_item(
                        sec_tags,
                        f"{tag_name} ({tag_cnt})",
                        "filter",
                        flt,
                        icon_name="tag",
                        tooltip=f"标记：{tag_name}",
                    )
                    filter_items[flt] = it
                sec_tags.setExpanded(True)

            # Section 3: Package Subdirectories (Package Mode only)
            if is_pkg and active_package is not None:
                sec_dirs = self._make_section_item("项目包目录（双击打开）", "pkg_dirs")
                self.tree.addTopLevelItem(sec_dirs)
                for sub_path_str, sub_label, ico_name, cnt_str in self._cached_subdir_counts:
                    dir_item = self._make_child_item(
                        sec_dirs,
                        f"{sub_label} ({cnt_str})",
                        "dir",
                        (sub_path_str, sub_label),
                        icon_name=ico_name,
                        tooltip=sub_path_str,
                    )
                    nested_children = self._cached_nested_subdirs.get(sub_path_str)
                    if nested_children:
                        for c_path, c_label, c_ico, c_cnt in nested_children:
                            self._make_child_item(
                                dir_item,
                                f"{c_label} ({c_cnt})",
                                "dir",
                                (c_path, c_label),
                                icon_name=c_ico,
                                tooltip=c_path,
                            )
                        dir_item.setExpanded(False)
                self._make_child_item(
                    sec_dirs,
                    f"数据库备份 (.bp2sw_backups · {self._cached_backup_count})",
                    "dir",
                    (str(active_package.backup_dir), "项目数据库备份目录"),
                    icon_name="database",
                    tooltip=str(active_package.backup_dir),
                )
                sec_dirs.setExpanded(True)

            # Section 4: Other valid recent packages
            if self._cached_other_recent:
                sec_recent = self._make_section_item("最近项目包（双击切换）", "recent")
                self.tree.addTopLevelItem(sec_recent)
                for pkg_p in self._cached_other_recent:
                    p_obj = Path(pkg_p)
                    self._make_child_item(
                        sec_recent,
                        p_obj.name,
                        "recent",
                        pkg_p,
                        icon_name="package",
                        tooltip=pkg_p,
                    )
                sec_recent.setExpanded(True)

            # Restore selection matching effective_filter
            target_item = filter_items.get(effective_filter)
            if target_item is not None:
                target_item.setSelected(True)
                self.tree.setCurrentItem(target_item)
            self._active_filter = effective_filter
            self._last_tree_signature = tree_sig
        finally:
            self.tree.blockSignals(False)
            self._syncing = False

        return self._active_filter

    def apply_theme(self, palette: ThemePalette) -> None:
        """Refresh monochrome SVG icons and re-polish dynamic property badges."""
        self._palette = palette
        fg = palette.text_secondary
        dis = palette.text_disabled
        white = "#ffffff"

        self.btn_panel_import.setIcon(make_icon("import", fg, disabled_color=dis, size=14))
        self.btn_panel_wizard.setIcon(make_icon("compass", fg, disabled_color=dis, size=14))
        self.btn_open_pkg_dir.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_backup_now.setIcon(make_icon("database", fg, disabled_color=dis, size=14))
        self.btn_pack_to_pkg.setIcon(make_icon("package", white, disabled_color=dis, size=14))
        self._repolish(self.lbl_mode_pill)

        # Refresh existing tree item icons recursively without rebuilding tree state
        def _refresh_icons(item: QTreeWidgetItem) -> None:
            for j in range(item.childCount()):
                child = item.child(j)
                ico_key = child.data(0, _ICON_KEY_ROLE)
                if isinstance(ico_key, str) and ico_key:
                    child.setIcon(0, make_icon(ico_key, fg, disabled_color=dis, size=14))
                if child.childCount() > 0:
                    _refresh_icons(child)

        for i in range(self.tree.topLevelItemCount()):
            _refresh_icons(self.tree.topLevelItem(i))

    def _on_open_pkg_dir_clicked(self) -> None:
        if self._active_pkg_root:
            self.open_path_requested.emit(self._active_pkg_root, Path(self._active_pkg_root).name)

    def _on_tree_selection_changed(self) -> None:
        if self._syncing:
            return
        items = self.tree.selectedItems()
        if not items:
            return
        data = items[0].data(0, _NODE_DATA_ROLE)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        node_kind, payload = data
        if node_kind == "filter" and isinstance(payload, tuple) and len(payload) == 2:
            fk, fv = str(payload[0]), str(payload[1])
            self._active_filter = (fk, fv)
            self.filter_changed.emit(fk, fv)

    def _on_tree_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if item is None:
            return
        data = item.data(0, _NODE_DATA_ROLE)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        node_kind, payload = data
        if node_kind == "dir" and isinstance(payload, tuple) and len(payload) == 2:
            self.open_path_requested.emit(str(payload[0]), str(payload[1]))
        elif node_kind == "recent" and isinstance(payload, str) and payload:
            self.open_recent_package_requested.emit(payload)

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        data = item.data(0, _NODE_DATA_ROLE)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        node_kind, payload = data
        menu = QMenu(self)
        if node_kind == "dir" and isinstance(payload, tuple) and len(payload) == 2:
            path_str, label = str(payload[0]), str(payload[1])
            low_lbl = label.lower()
            if "99_回收站_trash" in low_lbl or "99_重复隔离区_quarantine" in low_lbl:
                menu.addAction(
                    "管理回收站 (99_回收站_Trash)...",
                    lambda _c=False: self.open_file_manager_requested.emit(1),
                )
            elif self._is_package_mode and self._active_pkg_root:
                sources_root = Path(self._active_pkg_root).resolve() / "00_原始图纸_Sources"
                try:
                    p_res = Path(path_str).resolve()
                    is_sources_root = p_res == sources_root
                    is_under_sources = p_res.is_relative_to(sources_root) and not is_sources_root
                except (OSError, ValueError):
                    is_sources_root = False
                    is_under_sources = False
                if is_sources_root or is_under_sources:
                    rel = "" if is_sources_root else p_res.relative_to(sources_root).as_posix()
                    menu.addAction(
                        "打开项目文件与目录管理...",
                        lambda _c=False: self.open_file_manager_requested.emit(0),
                    )
                    menu.addAction(
                        "新建子文件夹...",
                        lambda _c=False, r=rel: self.create_folder_requested.emit(r),
                    )
                    if rel:
                        menu.addAction(
                            "重命名文件夹...",
                            lambda _c=False, r=rel: self.rename_folder_requested.emit(r),
                        )
                        menu.addAction(
                            "移动文件夹...",
                            lambda _c=False, r=rel: self.move_folder_requested.emit(r),
                        )
                        menu.addAction(
                            "移入回收站...",
                            lambda _c=False, r=rel: self.trash_folder_requested.emit(r),
                        )
                    menu.addSeparator()
            menu.addAction(
                "在资源管理器中打开",
                lambda _c=False, p=path_str, lbl=label: self.open_path_requested.emit(p, lbl),
            )
        elif (
            node_kind == "filter"
            and self._is_package_mode
            and isinstance(payload, tuple)
            and len(payload) == 2
            and str(payload[0]) == "group"
            and str(payload[1]) not in ("", _UNGROUPED_KEY)
        ):
            grp_rel = str(payload[1]).replace("\\", "/").strip("/")
            menu.addAction(
                "打开项目文件与目录管理...",
                lambda _c=False: self.open_file_manager_requested.emit(0),
            )
            menu.addAction(
                "新建子文件夹...",
                lambda _c=False, r=grp_rel: self.create_folder_requested.emit(r),
            )
            menu.addAction(
                "重命名文件夹...",
                lambda _c=False, r=grp_rel: self.rename_folder_requested.emit(r),
            )
            menu.addAction(
                "移动文件夹...",
                lambda _c=False, r=grp_rel: self.move_folder_requested.emit(r),
            )
            menu.addAction(
                "移入回收站...",
                lambda _c=False, r=grp_rel: self.trash_folder_requested.emit(r),
            )
        elif node_kind == "recent" and isinstance(payload, str) and payload:
            pkg_path = payload
            menu.addAction(
                "切换到此项目包",
                lambda _c=False, p=pkg_path: self.open_recent_package_requested.emit(p),
            )
            menu.addAction(
                "在资源管理器中打开",
                lambda _c=False, p=pkg_path: self.open_path_requested.emit(p, Path(p).name),
            )
        else:
            return
        menu.exec(self.tree.viewport().mapToGlobal(pos))
