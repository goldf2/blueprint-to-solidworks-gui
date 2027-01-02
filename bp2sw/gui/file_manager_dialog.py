"""Themed dialog for synced project folder/file management and unified Trash administration."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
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
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..dedup import (
    empty_all_trash,
    empty_trash_batch,
    list_trash_batches,
    restore_quarantine_batch,
)
from ..platform_utils import open_path_in_os
from ..project_store import EquipmentProjectPackage, ProjectStoreError
from ..schemas import TaskRecord
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_FOLDER_ROLE = Qt.ItemDataRole.UserRole
_TASK_ID_ROLE = Qt.ItemDataRole.UserRole
_ALL_NODE_KEY = "__ALL__"
_ROOT_NODE_KEY = ""

_REASON_LABELS: Dict[str, str] = {
    "dedup": "查重去重",
    "dedup_duplicate_tasks": "图纸查重去重",
    "dedup_disk_models": "磁盘模型去重",
    "manual_delete": "手动移入回收站",
}


def _fmt_size(size_bytes: int) -> str:
    n = max(0, int(size_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.2f} MB"


def _fmt_iso(raw_iso: str) -> str:
    text = str(raw_iso or "").strip()
    if not text:
        return "-"
    try:
        dt = datetime.datetime.fromisoformat(text)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


def _reason_label(raw_reason: str) -> str:
    r = str(raw_reason or "").strip()
    if r.startswith("trash_folder:"):
        return f"删除目录 ({r.split(':', 1)[1]})"
    return _REASON_LABELS.get(r, r or "其他")


def _prompt_target_folder(
    parent: QWidget,
    title: str,
    prompt_text: str,
    folders: Sequence[str],
    *,
    allow_root: bool = True,
    default_folder: str = "",
) -> Optional[str]:
    """Prompt user to choose an existing relative folder or type a new one; return None on cancel."""
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(440, 150)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(8)

    lbl = QLabel(prompt_text, dlg)
    lbl.setWordWrap(True)
    lay.addWidget(lbl)

    combo = QComboBox(dlg)
    combo.setEditable(True)
    if allow_root:
        combo.addItem("(根目录 Sources)", "")
    for f in folders:
        combo.addItem(f, f)
    if default_folder:
        idx = combo.findData(default_folder)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        else:
            combo.setEditText(default_folder)
    lay.addWidget(combo)

    btns = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        parent=dlg,
    )
    btns.accepted.connect(dlg.accept)
    btns.rejected.connect(dlg.reject)
    lay.addWidget(btns)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    cur_text = combo.currentText().strip()
    if allow_root and cur_text in ("", "(根目录 Sources)"):
        return ""
    return cur_text


def _prompt_rename_source_file(
    parent: QWidget,
    current_name: str,
) -> Optional[Tuple[str, bool]]:
    """Prompt for new filename and whether to sync drawing_number; return None on cancel."""
    dlg = QDialog(parent)
    dlg.setWindowTitle("重命名原图")
    dlg.resize(460, 155)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(8)

    lbl = QLabel("输入新的原图文件名（省略扩展名时将自动保留原后缀）：", dlg)
    lbl.setWordWrap(True)
    lay.addWidget(lbl)

    edit = QLineEdit(current_name, dlg)
    stem_len = len(Path(current_name).stem)
    if stem_len > 0:
        edit.setSelection(0, stem_len)
    lay.addWidget(edit)

    chk_dno = QCheckBox("同步根据新文件名更新图号", dlg)
    chk_dno.setChecked(True)
    lay.addWidget(chk_dno)

    btns = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        parent=dlg,
    )
    btns.accepted.connect(dlg.accept)
    btns.rejected.connect(dlg.reject)
    lay.addWidget(btns)

    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    new_name = edit.text().strip()
    if not new_name:
        return None
    return new_name, chk_dno.isChecked()


class ProjectFileManagerDialog(QDialog):
    """Synced project folder/file manager + unified Trash & legacy Quarantine manager."""

    project_mutated = Signal()
    locate_task_requested = Signal(str)

    def __init__(
        self,
        *,
        active_package: Optional[EquipmentProjectPackage],
        tasks: List[TaskRecord],
        trash_root: Path | str,
        legacy_quarantine_root: Optional[Path | str] = None,
        initial_tab: int = 0,
        palette: Optional[ThemePalette] = None,
        open_folder_cb: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._pkg: Optional[EquipmentProjectPackage] = active_package
        self._tasks: List[TaskRecord] = tasks
        self._trash_root: Path = Path(str(trash_root)).resolve()
        self._legacy_quarantine_root: Optional[Path] = (
            Path(str(legacy_quarantine_root)).resolve()
            if legacy_quarantine_root is not None and str(legacy_quarantine_root).strip()
            else None
        )
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._open_folder_cb = open_folder_cb

        self._selected_folder_key: str = _ALL_NODE_KEY
        self._trash_batches: List[Dict[str, Any]] = []
        self._visible_tasks: List[TaskRecord] = []

        self.setWindowTitle("项目文件、目录与回收站管理")
        self.resize(1040, 680)
        self._build_ui()
        self.refresh_all()
        if initial_tab in (0, 1):
            self.tabs.setCurrentIndex(initial_tab)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        pal = self._palette
        fg = pal.text_secondary
        dis = pal.text_disabled
        white = "#ffffff"

        root = QVBoxLayout(self)
        root.setSpacing(10)

        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, stretch=1)

        # ---- Tab 0: Project Folder & Source Manager ----
        tab_files = QWidget(self)
        tf_lay = QVBoxLayout(tab_files)
        tf_lay.setContentsMargins(10, 10, 10, 10)
        tf_lay.setSpacing(8)

        self.lbl_sync_hint = QLabel(
            "目录同步范围：00_原始图纸_Sources + 01_零件_Parts + 03_工程图_Drawings + 项目数据库",
            tab_files,
        )
        self.lbl_sync_hint.setObjectName("infoBanner")
        self.lbl_sync_hint.setWordWrap(True)
        tf_lay.addWidget(self.lbl_sync_hint)

        self.lbl_pkg_mode_warn = QLabel(
            "当前为临时/目录模式，目录同步与重命名仅在设备项目包 (.bp2sw) 模式下可用；"
            "可切换到「回收站」标签页管理或还原已移除的文件。",
            tab_files,
        )
        self.lbl_pkg_mode_warn.setObjectName("mutedLabel")
        self.lbl_pkg_mode_warn.setWordWrap(True)
        self.lbl_pkg_mode_warn.setVisible(self._pkg is None)
        tf_lay.addWidget(self.lbl_pkg_mode_warn)

        splitter = QSplitter(Qt.Orientation.Horizontal, tab_files)

        # Left pane: folder tree + folder action bar
        left_w = QWidget(splitter)
        lv = QVBoxLayout(left_w)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)

        self.folder_tree = QTreeWidget(left_w)
        self.folder_tree.setHeaderLabels(["目录 (00_原始图纸_Sources)"])
        self.folder_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.folder_tree.setIconSize(QSize(14, 14))
        self.folder_tree.itemSelectionChanged.connect(self._on_folder_selection_changed)
        lv.addWidget(self.folder_tree, stretch=1)

        f_btn_row1 = QHBoxLayout()
        f_btn_row1.setSpacing(5)
        self.btn_folder_new = QPushButton("新建文件夹", left_w)
        self.btn_folder_new.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))
        self.btn_folder_new.clicked.connect(self._on_create_folder)
        self.btn_folder_rename = QPushButton("重命名", left_w)
        self.btn_folder_rename.clicked.connect(self._on_rename_folder)
        self.btn_folder_move = QPushButton("移动文件夹", left_w)
        self.btn_folder_move.clicked.connect(self._on_move_folder)
        f_btn_row1.addWidget(self.btn_folder_new)
        f_btn_row1.addWidget(self.btn_folder_rename)
        f_btn_row1.addWidget(self.btn_folder_move)
        lv.addLayout(f_btn_row1)

        f_btn_row2 = QHBoxLayout()
        f_btn_row2.setSpacing(5)
        self.btn_folder_trash = QPushButton("移入回收站", left_w)
        self.btn_folder_trash.setObjectName("mutedDangerBtn")
        self.btn_folder_trash.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        self.btn_folder_trash.clicked.connect(self._on_trash_folder)
        self.btn_folder_open = QPushButton("打开目录", left_w)
        self.btn_folder_open.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_folder_open.clicked.connect(self._on_open_selected_folder)
        f_btn_row2.addWidget(self.btn_folder_trash)
        f_btn_row2.addWidget(self.btn_folder_open)
        lv.addLayout(f_btn_row2)

        splitter.addWidget(left_w)

        # Right pane: file table + file action bar
        right_w = QWidget(splitter)
        rv = QVBoxLayout(right_w)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(6)

        self.file_table = QTableWidget(0, 5, right_w)
        self.file_table.setHorizontalHeaderLabels(["文件名", "图号", "名称", "3D/工程图", "大小"])
        self.file_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.file_table.setShowGrid(False)
        self.file_table.setAlternatingRowColors(True)
        self.file_table.verticalHeader().setVisible(False)
        fhdr = self.file_table.horizontalHeader()
        fhdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        fhdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        fhdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        fhdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        fhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.file_table.setColumnWidth(2, 140)
        self.file_table.itemSelectionChanged.connect(self._sync_action_states)
        rv.addWidget(self.file_table, stretch=1)

        file_btn_row = QHBoxLayout()
        file_btn_row.setSpacing(6)
        self.btn_file_move = QPushButton("移动到文件夹...", right_w)
        self.btn_file_move.setIcon(make_icon("folder", fg, disabled_color=dis, size=14))
        self.btn_file_move.clicked.connect(self._on_move_selected_files)
        self.btn_file_rename = QPushButton("重命名原图...", right_w)
        self.btn_file_rename.clicked.connect(self._on_rename_selected_file)
        self.btn_file_trash = QPushButton("移入回收站", right_w)
        self.btn_file_trash.setObjectName("mutedDangerBtn")
        self.btn_file_trash.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        self.btn_file_trash.clicked.connect(self._on_trash_selected_files)
        self.btn_file_locate = QPushButton("在主列表定位", right_w)
        self.btn_file_locate.setIcon(make_icon("blueprint", fg, disabled_color=dis, size=14))
        self.btn_file_locate.clicked.connect(self._on_locate_selected_file)

        file_btn_row.addWidget(self.btn_file_move)
        file_btn_row.addWidget(self.btn_file_rename)
        file_btn_row.addWidget(self.btn_file_trash)
        file_btn_row.addStretch(1)
        file_btn_row.addWidget(self.btn_file_locate)
        rv.addLayout(file_btn_row)

        splitter.addWidget(right_w)
        splitter.setSizes([280, 720])
        tf_lay.addWidget(splitter, stretch=1)

        self.tabs.addTab(tab_files, "项目目录与原图管理")

        # ---- Tab 1: Unified Trash Manager ----
        tab_trash = QWidget(self)
        tt_lay = QVBoxLayout(tab_trash)
        tt_lay.setContentsMargins(10, 10, 10, 10)
        tt_lay.setSpacing(8)

        self.lbl_trash_hint = QLabel(
            f"回收站目录：{self._trash_root}（统一纳管查重去重、手动删除与历史隔离区批次）",
            tab_trash,
        )
        self.lbl_trash_hint.setObjectName("infoBanner")
        self.lbl_trash_hint.setWordWrap(True)
        tt_lay.addWidget(self.lbl_trash_hint)

        t_split = QSplitter(Qt.Orientation.Vertical, tab_trash)

        self.trash_batch_table = QTableWidget(0, 6, t_split)
        self.trash_batch_table.setHorizontalHeaderLabels(
            ["批次", "来源", "原因", "时间", "可还原 / 文件数", "大小"]
        )
        self.trash_batch_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.trash_batch_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.trash_batch_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.trash_batch_table.setShowGrid(False)
        self.trash_batch_table.setAlternatingRowColors(True)
        self.trash_batch_table.verticalHeader().setVisible(False)
        bhdr = self.trash_batch_table.horizontalHeader()
        bhdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        bhdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        bhdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        bhdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        bhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        bhdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.trash_batch_table.itemSelectionChanged.connect(self._on_trash_batch_selected)
        t_split.addWidget(self.trash_batch_table)

        self.trash_preview_table = QTableWidget(0, 4, t_split)
        self.trash_preview_table.setHorizontalHeaderLabels(["类别", "图号", "原始路径", "大小"])
        self.trash_preview_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.trash_preview_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.trash_preview_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.trash_preview_table.setShowGrid(False)
        self.trash_preview_table.setAlternatingRowColors(True)
        self.trash_preview_table.verticalHeader().setVisible(False)
        phdr = self.trash_preview_table.horizontalHeader()
        phdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        phdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        phdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        phdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        t_split.addWidget(self.trash_preview_table)
        t_split.setSizes([250, 240])
        tt_lay.addWidget(t_split, stretch=1)

        trash_btn_row = QHBoxLayout()
        trash_btn_row.setSpacing(6)
        self.btn_trash_restore = QPushButton("还原选中批次", tab_trash)
        self.btn_trash_restore.setObjectName("primaryBtn")
        self.btn_trash_restore.setIcon(make_icon("rotate-ccw", white, disabled_color=dis, size=14))
        self.btn_trash_restore.clicked.connect(self._on_restore_trash_batch)

        self.btn_trash_empty_one = QPushButton("彻底清空选中批次", tab_trash)
        self.btn_trash_empty_one.setObjectName("mutedDangerBtn")
        self.btn_trash_empty_one.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        self.btn_trash_empty_one.clicked.connect(self._on_empty_selected_batch)

        self.btn_trash_empty_all = QPushButton("清空全部回收站", tab_trash)
        self.btn_trash_empty_all.setObjectName("mutedDangerBtn")
        self.btn_trash_empty_all.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        self.btn_trash_empty_all.clicked.connect(self._on_empty_all_trash)

        self.btn_trash_open_dir = QPushButton("打开回收站目录", tab_trash)
        self.btn_trash_open_dir.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_trash_open_dir.clicked.connect(self._on_open_trash_dir)

        trash_btn_row.addWidget(self.btn_trash_restore)
        trash_btn_row.addWidget(self.btn_trash_empty_one)
        trash_btn_row.addWidget(self.btn_trash_empty_all)
        trash_btn_row.addStretch(1)
        trash_btn_row.addWidget(self.btn_trash_open_dir)
        tt_lay.addLayout(trash_btn_row)

        self.tabs.addTab(tab_trash, "回收站 (99_回收站_Trash)")

        # ---- Bottom Close Bar ----
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_refresh = QPushButton("刷新", self)
        self.btn_refresh.clicked.connect(self.refresh_all)
        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.accept)
        bottom.addWidget(self.btn_refresh)
        bottom.addWidget(self.btn_close)
        root.addLayout(bottom)

    # ------------------------------------------------------------------
    # Data Refresh
    # ------------------------------------------------------------------
    def _open_dir_external(self, path: Path, label: str) -> None:
        if not path.exists():
            QMessageBox.information(self, label, f"目录尚未创建：\n{path}")
            return
        if callable(self._open_folder_cb):
            self._open_folder_cb(str(path))
        else:
            try:
                open_path_in_os(path)
            except OSError as exc:
                QMessageBox.warning(self, "无法打开目录", f"无法打开 {label}：\n{path}\n\n{exc}")

    def _task_rel_folder(self, task: TaskRecord) -> str:
        if self._pkg is None:
            return ""
        src = (task.source_path or task.image_path or "").strip()
        if src:
            try:
                p = Path(src).resolve()
                s_root = self._pkg.sources_dir.resolve()
                if p.is_relative_to(s_root):
                    rel = p.parent.relative_to(s_root)
                    return "" if str(rel) == "." else rel.as_posix()
            except (OSError, ValueError):
                pass
        return (task.source_group or "").replace("\\", "/").strip("/")

    def refresh_all(self) -> None:
        self._refresh_folder_tree()
        self._refresh_file_table()
        self._refresh_trash_tab()
        self._sync_action_states()

    def _refresh_folder_tree(self) -> None:
        fg = self._palette.text_secondary
        dis = self._palette.text_disabled
        folder_ico = make_icon("folder", fg, disabled_color=dis, size=14)
        self.folder_tree.blockSignals(True)
        try:
            self.folder_tree.clear()
            if self._pkg is None:
                return
            folders = self._pkg.list_source_folders(self._tasks)
            direct_counts: Dict[str, int] = {}
            for t in self._tasks:
                rf = self._task_rel_folder(t)
                direct_counts[rf.lower()] = direct_counts.get(rf.lower(), 0) + 1

            def _subtree_count(prefix: str) -> int:
                pl = prefix.lower()
                total = direct_counts.get(pl, 0)
                for k, cnt in direct_counts.items():
                    if pl and k.startswith(pl + "/"):
                        total += cnt
                return total

            it_all = QTreeWidgetItem([f"全部原图 ({len(self._tasks)})"])
            it_all.setData(0, _FOLDER_ROLE, _ALL_NODE_KEY)
            it_all.setIcon(0, make_icon("blueprint", fg, disabled_color=dis, size=14))
            self.folder_tree.addTopLevelItem(it_all)

            root_cnt = direct_counts.get("", 0)
            it_root = QTreeWidgetItem([f"根目录 (Sources) ({root_cnt})"])
            it_root.setData(0, _FOLDER_ROLE, _ROOT_NODE_KEY)
            it_root.setIcon(0, folder_ico)
            it_all.addChild(it_root)

            nodes: Dict[str, QTreeWidgetItem] = {}
            target_item: Optional[QTreeWidgetItem] = (
                it_all
                if self._selected_folder_key == _ALL_NODE_KEY
                else (it_root if self._selected_folder_key == _ROOT_NODE_KEY else None)
            )
            for f_rel in folders:
                parts = f_rel.split("/")
                parent_item = it_root
                for idx in range(len(parts)):
                    prefix = "/".join(parts[: idx + 1])
                    key = prefix.lower()
                    if key not in nodes:
                        cnt = _subtree_count(prefix)
                        node = QTreeWidgetItem([f"{parts[idx]} ({cnt})"])
                        node.setData(0, _FOLDER_ROLE, prefix)
                        node.setToolTip(0, prefix)
                        node.setIcon(0, folder_ico)
                        parent_item.addChild(node)
                        nodes[key] = node
                        if prefix.lower() == self._selected_folder_key.lower():
                            target_item = node
                    parent_item = nodes[key]

            self.folder_tree.expandAll()
            if target_item is None:
                target_item = it_all
                self._selected_folder_key = _ALL_NODE_KEY
            self.folder_tree.setCurrentItem(target_item)
            target_item.setSelected(True)
        finally:
            self.folder_tree.blockSignals(False)

    def _refresh_file_table(self) -> None:
        self.file_table.setRowCount(0)
        self._visible_tasks = []
        if self._pkg is None:
            return
        sel = self._selected_folder_key
        for t in self._tasks:
            rf = self._task_rel_folder(t)
            if sel == _ALL_NODE_KEY:
                pass
            elif sel == _ROOT_NODE_KEY:
                if rf != "":
                    continue
            else:
                sl = sel.lower()
                rfl = rf.lower()
                if rfl != sl and not rfl.startswith(sl + "/"):
                    continue
            self._visible_tasks.append(t)

        self.file_table.setRowCount(len(self._visible_tasks))
        for row_idx, t in enumerate(self._visible_tasks):
            src = (t.source_path or t.image_path or "").strip()
            fname = Path(src).name if src else "-"
            dno = (t.drawing_number or "").strip() or "-"
            pname = (t.part_name or "").strip() or "-"
            art_bits: List[str] = []
            if t.part_path and os.path.isfile(t.part_path):
                art_bits.append("3D")
            if t.step_path and os.path.isfile(t.step_path):
                art_bits.append("STEP")
            if t.drawing_path and os.path.isfile(t.drawing_path):
                art_bits.append("DRW")
            if t.pdf_path and os.path.isfile(t.pdf_path):
                art_bits.append("PDF")
            art_text = "/".join(art_bits) if art_bits else "-"
            sz = int(t.file_size or 0)
            if sz <= 0 and src and os.path.isfile(src):
                try:
                    sz = int(os.stat(src).st_size)
                except OSError:
                    sz = 0

            it_name = QTableWidgetItem(fname)
            it_name.setData(_TASK_ID_ROLE, t.task_id)
            it_name.setToolTip(src)
            self.file_table.setItem(row_idx, 0, it_name)
            self.file_table.setItem(row_idx, 1, QTableWidgetItem(dno))
            self.file_table.setItem(row_idx, 2, QTableWidgetItem(pname))
            self.file_table.setItem(row_idx, 3, QTableWidgetItem(art_text))
            self.file_table.setItem(row_idx, 4, QTableWidgetItem(_fmt_size(sz) if sz > 0 else "-"))

    def _refresh_trash_tab(self) -> None:
        self._trash_batches = list_trash_batches(
            self._trash_root,
            legacy_quarantine_root=self._legacy_quarantine_root,
        )
        self.trash_batch_table.blockSignals(True)
        try:
            self.trash_batch_table.setRowCount(len(self._trash_batches))
            for row_idx, info in enumerate(self._trash_batches):
                b_name = str(info.get("batch_name") or "")
                kind_lbl = "回收站" if info.get("source_root_kind") == "trash" else "历史隔离区"
                reason_lbl = _reason_label(str(info.get("reason") or ""))
                created_lbl = _fmt_iso(str(info.get("created_at") or ""))
                restorable = int(info.get("restorable_count") or 0)
                total = int(info.get("entry_count") or info.get("total_count") or 0)
                total_bytes = int(info.get("total_bytes") or 0)

                it_b = QTableWidgetItem(b_name)
                it_b.setToolTip(str(info.get("batch_dir") or ""))
                self.trash_batch_table.setItem(row_idx, 0, it_b)
                self.trash_batch_table.setItem(row_idx, 1, QTableWidgetItem(kind_lbl))
                self.trash_batch_table.setItem(row_idx, 2, QTableWidgetItem(reason_lbl))
                self.trash_batch_table.setItem(row_idx, 3, QTableWidgetItem(created_lbl))
                self.trash_batch_table.setItem(row_idx, 4, QTableWidgetItem(f"{restorable} / {total}"))
                self.trash_batch_table.setItem(row_idx, 5, QTableWidgetItem(_fmt_size(total_bytes)))
            if self._trash_batches:
                self.trash_batch_table.selectRow(0)
        finally:
            self.trash_batch_table.blockSignals(False)
        self._refresh_trash_preview()
        tab_title = (
            f"回收站 (99_回收站_Trash · {len(self._trash_batches)})"
            if self._trash_batches
            else "回收站 (99_回收站_Trash)"
        )
        self.tabs.setTabText(1, tab_title)

    def _selected_trash_batch(self) -> Optional[Dict[str, Any]]:
        rows = self.trash_batch_table.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        if 0 <= idx < len(self._trash_batches):
            return self._trash_batches[idx]
        return None

    def _refresh_trash_preview(self) -> None:
        self.trash_preview_table.setRowCount(0)
        batch = self._selected_trash_batch()
        if not batch:
            return
        entries = batch.get("entries") or []
        self.trash_preview_table.setRowCount(len(entries))
        for row_idx, item in enumerate(entries):
            cat_raw = str(item.get("category") or "")
            cat_lbl = "原始图纸" if cat_raw == "source_drawing" else "3D / 工程图"
            dno = str(item.get("drawing_number") or "-")
            orig = str(item.get("original_path") or "-")
            sz = int(item.get("file_size") or 0)
            self.trash_preview_table.setItem(row_idx, 0, QTableWidgetItem(cat_lbl))
            self.trash_preview_table.setItem(row_idx, 1, QTableWidgetItem(dno))
            it_orig = QTableWidgetItem(orig)
            it_orig.setToolTip(orig)
            self.trash_preview_table.setItem(row_idx, 2, it_orig)
            self.trash_preview_table.setItem(row_idx, 3, QTableWidgetItem(_fmt_size(sz)))

    def _selected_folder_rel(self) -> Optional[str]:
        if self._selected_folder_key in (_ALL_NODE_KEY, _ROOT_NODE_KEY):
            return None
        return self._selected_folder_key

    def _selected_tasks(self) -> List[TaskRecord]:
        rows = sorted({idx.row() for idx in self.file_table.selectionModel().selectedRows()})
        return [self._visible_tasks[r] for r in rows if 0 <= r < len(self._visible_tasks)]

    def _sync_action_states(self) -> None:
        is_pkg = self._pkg is not None
        has_real_folder = is_pkg and (self._selected_folder_rel() is not None)
        sel_tasks = self._selected_tasks()
        has_tasks = is_pkg and bool(sel_tasks)
        has_one_task = is_pkg and len(sel_tasks) == 1
        has_batch = self._selected_trash_batch() is not None

        self.btn_folder_new.setEnabled(is_pkg)
        self.btn_folder_rename.setEnabled(has_real_folder)
        self.btn_folder_move.setEnabled(has_real_folder)
        self.btn_folder_trash.setEnabled(has_real_folder)
        self.btn_folder_open.setEnabled(is_pkg)

        self.btn_file_move.setEnabled(has_tasks)
        self.btn_file_rename.setEnabled(has_one_task)
        self.btn_file_trash.setEnabled(has_tasks)
        self.btn_file_locate.setEnabled(has_one_task)

        self.btn_trash_restore.setEnabled(has_batch)
        self.btn_trash_empty_one.setEnabled(has_batch)
        self.btn_trash_empty_all.setEnabled(bool(self._trash_batches))
        self.btn_trash_open_dir.setEnabled(True)

    # ------------------------------------------------------------------
    # Slots — Tab 0
    # ------------------------------------------------------------------
    def _on_folder_selection_changed(self) -> None:
        items = self.folder_tree.selectedItems()
        if items:
            raw_key = items[0].data(0, _FOLDER_ROLE)
            self._selected_folder_key = str(raw_key) if raw_key is not None else _ALL_NODE_KEY
        self._refresh_file_table()
        self._sync_action_states()

    def _on_create_folder(self) -> None:
        if self._pkg is None:
            return
        parent_rel = self._selected_folder_rel() or ""
        default_text = f"{parent_rel}/" if parent_rel else ""
        raw, ok = QInputDialog.getText(
            self,
            "新建文件夹",
            "输入相对于 00_原始图纸_Sources 的文件夹名称（支持多级，如 机架/底板）：",
            text=default_text,
        )
        if not ok or not raw.strip():
            return
        try:
            created = self._pkg.create_source_folder(raw.strip())
        except ProjectStoreError as exc:
            QMessageBox.warning(self, "新建文件夹失败", str(exc))
            return
        self._selected_folder_key = created
        self.refresh_all()
        self.project_mutated.emit()

    def _on_rename_folder(self) -> None:
        if self._pkg is None:
            return
        old_rel = self._selected_folder_rel()
        if not old_rel:
            return
        parts = old_rel.split("/")
        cur_leaf = parts[-1]
        new_leaf, ok = QInputDialog.getText(
            self,
            "重命名文件夹",
            f"将文件夹「{old_rel}」重命名为（同步 Sources + Parts + Drawings + DB）：",
            text=cur_leaf,
        )
        if not ok or not new_leaf.strip():
            return
        leaf_clean = new_leaf.strip()
        if "/" in leaf_clean or "\\" in leaf_clean:
            QMessageBox.warning(self, "重命名失败", "名称不能包含路径分隔符；如需调整层级请使用「移动文件夹」。")
            return
        new_rel = "/".join([*parts[:-1], leaf_clean])
        res = self._pkg.rename_or_move_folder(old_rel, new_rel, self._tasks)
        self._handle_folder_op_result("重命名文件夹", res, new_selection=new_rel)

    def _on_move_folder(self) -> None:
        if self._pkg is None:
            return
        old_rel = self._selected_folder_rel()
        if not old_rel:
            return
        folders = self._pkg.list_source_folders(self._tasks)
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
        res = self._pkg.rename_or_move_folder(old_rel, new_rel, self._tasks)
        self._handle_folder_op_result("移动文件夹", res, new_selection=new_rel)

    def _handle_folder_op_result(self, title: str, res: Dict[str, Any], *, new_selection: str) -> None:
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, f"{title}失败", errs or "操作未能完成。")
            self.refresh_all()
            return
        self._selected_folder_key = new_selection
        self.refresh_all()
        self.project_mutated.emit()

    def _on_trash_folder(self) -> None:
        if self._pkg is None:
            return
        rel = self._selected_folder_rel()
        if not rel:
            return
        ans = QMessageBox.question(
            self,
            "移入回收站",
            f"确认将文件夹「{rel}」及其关联的 3D/工程图文件一并移入回收站（99_回收站_Trash）吗？\n\n"
            "操作可逆，随时可在「回收站」标签页一键还原。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = self._pkg.move_folder_to_trash(rel, self._tasks)
        if res.get("status") == "error":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移入回收站失败", errs or "未能完成操作。")
            return
        if res.get("remaining_tasks") is not None:
            self._tasks[:] = list(res["remaining_tasks"])
        self._selected_folder_key = _ALL_NODE_KEY
        self.refresh_all()
        self.project_mutated.emit()

    def _on_open_selected_folder(self) -> None:
        if self._pkg is None:
            return
        rel = self._selected_folder_rel()
        target = self._pkg.sources_dir / rel if rel else self._pkg.sources_dir
        self._open_dir_external(target, rel or "00_原始图纸_Sources")

    def _on_move_selected_files(self) -> None:
        if self._pkg is None:
            return
        sel = self._selected_tasks()
        if not sel:
            return
        folders = self._pkg.list_source_folders(self._tasks)
        target = _prompt_target_folder(
            self,
            "移动到文件夹",
            f"将选中的 {len(sel)} 个图纸及其 3D/工程图同步移动到目标目录：",
            folders,
            allow_root=True,
        )
        if target is None:
            return
        res = self._pkg.move_tasks_to_folder(sel, target, self._tasks)
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移动失败", errs or "未能完成移动。")
            return
        self.refresh_all()
        self.project_mutated.emit()

    def _on_rename_selected_file(self) -> None:
        if self._pkg is None:
            return
        sel = self._selected_tasks()
        if len(sel) != 1:
            return
        task = sel[0]
        src = (task.source_path or task.image_path or "").strip()
        cur_name = Path(src).name if src else ""
        prompted = _prompt_rename_source_file(self, cur_name)
        if prompted is None:
            return
        new_name, sync_dno = prompted
        res = self._pkg.rename_task_source_file(
            task,
            new_name,
            self._tasks,
            update_drawing_number=sync_dno,
        )
        if res.get("status") != "ok":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "重命名原图失败", errs or "未能完成重命名。")
            return
        self.refresh_all()
        self.project_mutated.emit()

    def _on_trash_selected_files(self) -> None:
        if self._pkg is None:
            return
        sel = self._selected_tasks()
        if not sel:
            return
        ans = QMessageBox.question(
            self,
            "移入回收站",
            f"确认将选中的 {len(sel)} 项原图及其关联 3D/工程图移入回收站（可还原）吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = self._pkg.move_tasks_to_trash(sel, self._tasks, reason="manual_delete")
        if res.get("status") == "error":
            errs = "\n".join(str(e.get("error") or e) for e in (res.get("errors") or ()))
            QMessageBox.warning(self, "移入回收站失败", errs or "未能完成操作。")
            return
        if res.get("remaining_tasks") is not None:
            self._tasks[:] = list(res["remaining_tasks"])
        self.refresh_all()
        self.project_mutated.emit()

    def _on_locate_selected_file(self) -> None:
        sel = self._selected_tasks()
        if len(sel) != 1:
            return
        self.locate_task_requested.emit(sel[0].task_id)

    # ------------------------------------------------------------------
    # Slots — Tab 1
    # ------------------------------------------------------------------
    def _on_trash_batch_selected(self) -> None:
        self._refresh_trash_preview()
        self._sync_action_states()

    def _on_restore_trash_batch(self) -> None:
        batch = self._selected_trash_batch()
        if not batch:
            return
        b_dir = str(batch.get("batch_dir") or "")
        if self._pkg is not None:
            res = self._pkg.restore_trash_batch_into_package(b_dir, self._tasks)
            msg = str(res.get("summary") or "")
            if int(res.get("restored_tasks") or 0) > 0:
                msg += f"；已恢复 {res['restored_tasks']} 条任务记录"
            errs = res.get("errors") or []
            if errs:
                QMessageBox.warning(self, "还原结果", f"{msg}\n\n" + "\n".join(str(e) for e in errs[:5]))
            else:
                QMessageBox.information(self, "还原完成", msg or "已还原选中批次。")
        else:
            rep = restore_quarantine_batch(b_dir)
            if rep.failed or rep.skipped_conflict:
                QMessageBox.warning(self, "还原结果", rep.summary_line())
            else:
                QMessageBox.information(self, "还原完成", rep.summary_line())
        self.refresh_all()
        self.project_mutated.emit()

    def _allowed_trash_roots(self) -> List[Path]:
        roots: List[Path] = [self._trash_root]
        if self._legacy_quarantine_root is not None:
            roots.append(self._legacy_quarantine_root)
        return roots

    def _on_empty_selected_batch(self) -> None:
        batch = self._selected_trash_batch()
        if not batch:
            return
        b_name = str(batch.get("batch_name") or "")
        ans = QMessageBox.warning(
            self,
            "彻底清空批次",
            f"确定要永久删除回收站批次「{b_name}」吗？\n\n此操作不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = empty_trash_batch(str(batch.get("batch_dir") or ""), self._allowed_trash_roots())
        if res.get("status") == "ok":
            QMessageBox.information(
                self,
                "已清空",
                f"已永久删除 {res.get('deleted_files', 0)} 个文件（{_fmt_size(int(res.get('deleted_bytes') or 0))}）。",
            )
        else:
            QMessageBox.warning(
                self,
                "清空结果",
                "\n".join(str(e) for e in (res.get("errors") or ("删除未完成",))[:5]),
            )
        self.refresh_all()

    def _on_empty_all_trash(self) -> None:
        if not self._trash_batches:
            return
        ans = QMessageBox.warning(
            self,
            "清空全部回收站",
            f"确定要永久删除回收站中的全部 {len(self._trash_batches)} 个批次吗？\n\n此操作不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        res = empty_all_trash(
            self._trash_root,
            legacy_quarantine_root=self._legacy_quarantine_root,
        )
        if res.get("status") == "ok":
            QMessageBox.information(
                self,
                "回收站已清空",
                f"已清空 {res.get('deleted_batches', 0)} 个批次、"
                f"{res.get('deleted_files', 0)} 个文件"
                f"（{_fmt_size(int(res.get('deleted_bytes') or 0))}）。",
            )
        else:
            QMessageBox.warning(
                self,
                "清空结果",
                "\n".join(str(e) for e in (res.get("errors") or ("删除未完成",))[:5]),
            )
        self.refresh_all()

    def _on_open_trash_dir(self) -> None:
        self._open_dir_external(self._trash_root, "回收站 (99_回收站_Trash)")
