"""Interactive multi-folder / subfolder tree import dialog with format filters."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..folder_scanner import (
    FORMAT_GROUP_LABELS,
    MultiFolderScanResult,
    ScannedFile,
    ScannedFolderNode,
    collect_selected_files,
    is_ignored_dir_name,
    normalize_root_folders,
    scan_folders,
)
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_DIR_KEY_ROLE = Qt.ItemDataRole.UserRole
_ROOT_PATH_ROLE = Qt.ItemDataRole.UserRole + 1
_DIRECT_FILES_LABEL = "（本目录文件）"


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _format_ext_summary(counts: Dict[str, int]) -> str:
    if not counts:
        return "-"
    parts = [
        f"{ext.lstrip('.').upper()}:{cnt}"
        for ext, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return " / ".join(parts)


class MultiFolderImportDialog(QDialog):
    """Select multiple folders & subfolders, filter drawing formats, and pick optional BOM."""

    def __init__(
        self,
        initial_folders: Optional[Sequence[str]] = None,
        last_dir: str = "",
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
        existing_task_keys: Optional[Sequence[str]] = None,
        import_destination_hint: str = "",
    ):
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._last_dir: str = last_dir
        self._root_folders: List[str] = []
        self._scan_result: MultiFolderScanResult = MultiFolderScanResult()
        self._syncing_tree: bool = False
        self._all_items: List[QTreeWidgetItem] = []
        self._item_meta: List[Tuple[QTreeWidgetItem, ScannedFolderNode, bool]] = []
        self._existing_task_keys: List[str] = list(existing_task_keys or [])
        self._import_destination_hint: str = (import_destination_hint or "").strip()

        self.setWindowTitle("多文件夹扫描导入图纸")
        self.resize(820, 580)
        self.setAcceptDrops(True)

        self._build_ui()
        if initial_folders:
            self.add_folders(initial_folders)
        else:
            self._refresh_summary()

    def _build_ui(self) -> None:
        pal = self._palette
        root_layout = QVBoxLayout(self)
        root_layout.setSpacing(10)

        self.lbl_dest_hint = QLabel(self._import_destination_hint)
        self.lbl_dest_hint.setObjectName("infoBanner")
        self.lbl_dest_hint.setWordWrap(True)
        self.lbl_dest_hint.setVisible(bool(self._import_destination_hint))
        root_layout.addWidget(self.lbl_dest_hint)

        # Top action row
        top_row = QHBoxLayout()
        top_row.setSpacing(6)

        self.btn_add_folder = QPushButton("添加文件夹...")
        self.btn_add_folder.setIconSize(QSize(14, 14))
        self.btn_add_folder.setIcon(make_icon("folder", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_add_folder.clicked.connect(self._on_add_folder_clicked)

        self.btn_remove_root = QPushButton("移除所选根目录")
        self.btn_remove_root.setIconSize(QSize(14, 14))
        self.btn_remove_root.setIcon(make_icon("trash", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_remove_root.setEnabled(False)
        self.btn_remove_root.clicked.connect(self._on_remove_selected_root)

        self.btn_check_all = QPushButton("全选目录")
        self.btn_check_all.setIconSize(QSize(14, 14))
        self.btn_check_all.setIcon(make_icon("list-checks", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_check_all.clicked.connect(lambda: self._set_all_roots_checked(True))

        self.btn_check_none = QPushButton("全不选")
        self.btn_check_none.clicked.connect(lambda: self._set_all_roots_checked(False))

        top_row.addWidget(self.btn_add_folder)
        top_row.addWidget(self.btn_remove_root)
        top_row.addStretch(1)
        top_row.addWidget(self.btn_check_all)
        top_row.addWidget(self.btn_check_none)
        root_layout.addLayout(top_row)

        # Format filter row
        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(12)
        lbl_fmt = QLabel("格式筛选:")
        lbl_fmt.setObjectName("mutedLabel")
        fmt_row.addWidget(lbl_fmt)

        self.format_checks: Dict[str, QCheckBox] = {}
        for group_key in ("cad", "wmf", "image", "doc"):
            cb = QCheckBox(FORMAT_GROUP_LABELS[group_key])
            cb.setChecked(True)
            cb.toggled.connect(self._on_filter_changed)
            self.format_checks[group_key] = cb
            fmt_row.addWidget(cb)

        fmt_row.addStretch(1)

        self.chk_dedup_across = QCheckBox("跨文件夹同图号去重")
        self.chk_dedup_across.setChecked(False)
        self.chk_dedup_across.setToolTip(
            "按规范化图号跨目录去重，格式优先级：DWG > DXF > 图片 > WMF > PDF"
        )
        self.chk_dedup_across.toggled.connect(self._refresh_summary)
        fmt_row.addWidget(self.chk_dedup_across)
        root_layout.addLayout(fmt_row)

        # Folder tree
        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["目录 / 子文件夹", "图纸数", "格式分布"])
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setAlternatingRowColors(True)
        hdr = self.tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(1, 80)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(2, 230)
        self.tree.itemChanged.connect(self._on_tree_item_changed)
        self.tree.itemSelectionChanged.connect(self._on_tree_selection_changed)
        root_layout.addWidget(self.tree, stretch=1)

        # Optional BOM selector row
        self.bom_container = QWidget()
        bom_row = QHBoxLayout(self.bom_container)
        bom_row.setContentsMargins(0, 0, 0, 0)
        bom_row.setSpacing(8)
        self.chk_load_bom = QCheckBox("自动加载 BOM 清单")
        self.chk_load_bom.setChecked(True)
        self.cb_bom = QComboBox()
        self.cb_bom.setMinimumWidth(360)
        self.chk_load_bom.toggled.connect(self.cb_bom.setEnabled)
        bom_row.addWidget(self.chk_load_bom)
        bom_row.addWidget(self.cb_bom, stretch=1)
        self.bom_container.setVisible(False)
        root_layout.addWidget(self.bom_container)

        self.chk_replace_outside = QCheckBox("清理列表中非本次所选的旧任务")
        self.chk_replace_outside.setChecked(True)
        self.chk_replace_outside.setToolTip(
            "勾选后仅保留本次所选文件夹内的图纸并清除其他旧任务（不删除磁盘文件）；取消勾选则以追加模式合并。"
        )
        self.chk_replace_outside.setVisible(bool(self._existing_task_keys))
        self.chk_replace_outside.toggled.connect(self._refresh_summary)
        root_layout.addWidget(self.chk_replace_outside)

        # Summary banner
        self.lbl_summary = QLabel("")
        self.lbl_summary.setObjectName("infoBanner")
        self.lbl_summary.setWordWrap(True)
        root_layout.addWidget(self.lbl_summary)

        # Bottom action row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_confirm = QPushButton("导入所选图纸 (0)")
        self.btn_confirm.setObjectName("primaryBtn")
        self.btn_confirm.setIconSize(QSize(14, 14))
        self.btn_confirm.setIcon(make_icon("import", "#ffffff", disabled_color=pal.text_disabled, size=14))
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self.accept)

        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        root_layout.addLayout(btn_row)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def add_folders(self, folders: Sequence[str]) -> None:
        valid_new = [
            os.path.abspath(f)
            for f in folders
            if f and os.path.isdir(f) and not is_ignored_dir_name(os.path.basename(os.path.abspath(f)))
        ]
        if not valid_new:
            return
        self._last_dir = valid_new[-1]
        prev_unchecked = self._capture_unchecked_dir_keys()
        self._root_folders = normalize_root_folders(self._root_folders + valid_new)
        self._rescan_and_rebuild(prev_unchecked)

    def root_folders(self) -> List[str]:
        return list(self._root_folders)

    def selected_files(self) -> List[ScannedFile]:
        files, _removed = collect_selected_files(
            self._scan_result.roots,
            self._selected_dir_keys(),
            enabled_groups=self._enabled_format_groups(),
            dedup_across_folders=self.chk_dedup_across.isChecked(),
        )
        return files

    def selected_bom_path(self) -> Optional[str]:
        if self.cb_bom.count() == 0 or self.bom_container.isHidden() or not self.chk_load_bom.isChecked():
            return None
        data = self.cb_bom.currentData()
        return str(data) if data else None

    def replace_outside_tasks(self) -> bool:
        return bool(self._existing_task_keys and self.chk_replace_outside.isChecked())

    # ------------------------------------------------------------------
    # Drag & Drop
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if not url.isLocalFile():
                    continue
                local = url.toLocalFile()
                if os.path.isdir(local) and not is_ignored_dir_name(os.path.basename(os.path.abspath(local))):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        dirs: List[str] = []
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            local = url.toLocalFile()
            if os.path.isdir(local) and not is_ignored_dir_name(os.path.basename(os.path.abspath(local))):
                dirs.append(local)
        if not dirs:
            event.ignore()
            return
        self.add_folders(dirs)
        event.acceptProposedAction()

    # ------------------------------------------------------------------
    # Internal Tree & Summary Logic
    # ------------------------------------------------------------------
    def _iter_tree_items(self) -> Iterator[QTreeWidgetItem]:
        for item in self._all_items:
            yield item

    def _enabled_format_groups(self) -> Set[str]:
        return {k for k, cb in self.format_checks.items() if cb.isChecked()}

    def _capture_unchecked_dir_keys(self) -> Set[str]:
        unchecked: Set[str] = set()
        for item in self._all_items:
            raw_key = item.data(0, _DIR_KEY_ROLE)
            if raw_key and item.checkState(0) == Qt.CheckState.Unchecked:
                unchecked.add(str(raw_key))
        return unchecked

    def _selected_dir_keys(self) -> Set[str]:
        selected: Set[str] = set()
        for item in self._all_items:
            raw_key = item.data(0, _DIR_KEY_ROLE)
            if raw_key and item.checkState(0) == Qt.CheckState.Checked:
                selected.add(str(raw_key))
        return selected

    def _rescan_and_rebuild(self, prev_unchecked: Optional[Set[str]] = None) -> None:
        prev_unchecked = prev_unchecked or set()
        self._scan_result = scan_folders(self._root_folders)

        self._syncing_tree = True
        try:
            self.tree.clear()
            self._all_items = []
            self._item_meta = []

            for root_node in self._scan_result.roots:
                root_item = self._create_tree_item(root_node, root_path=root_node.path, prev_unchecked=prev_unchecked)
                self.tree.addTopLevelItem(root_item)
                self._populate_children(root_item, root_node, prev_unchecked)
                root_item.setExpanded(True)
                for idx in range(root_item.childCount()):
                    root_item.child(idx).setExpanded(True)

            # Recompute tristate upward after loading preserved unchecked states
            for i in range(self.tree.topLevelItemCount()):
                self._recompute_subtree_tristate(self.tree.topLevelItem(i))
        finally:
            self._syncing_tree = False

        self._refresh_bom_candidates()
        self._refresh_tree_counts()
        self._on_tree_selection_changed()
        self._refresh_summary()

    def _create_tree_item(
        self,
        node: ScannedFolderNode,
        *,
        root_path: str,
        prev_unchecked: Set[str],
    ) -> QTreeWidgetItem:
        has_both = bool(node.files and node.children)
        dir_key = _norm_key(node.path)
        item = QTreeWidgetItem([node.name, "0", "-"])
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        # Aggregate container nodes keep UserRole=None so direct files are controlled
        # exclusively by their synthetic "（本目录文件）" leaf child.
        item.setData(0, _DIR_KEY_ROLE, None if has_both else dir_key)
        item.setData(0, _ROOT_PATH_ROLE, root_path)
        item.setToolTip(0, node.path)
        item.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
        if has_both:
            item.setCheckState(0, Qt.CheckState.Checked)
        else:
            item.setCheckState(
                0,
                Qt.CheckState.Unchecked if dir_key in prev_unchecked else Qt.CheckState.Checked,
            )
        self._all_items.append(item)
        self._item_meta.append((item, node, False))
        return item

    def _populate_children(
        self,
        parent_item: QTreeWidgetItem,
        parent_node: ScannedFolderNode,
        prev_unchecked: Set[str],
    ) -> None:
        if parent_node.files and parent_node.children:
            dir_key = _norm_key(parent_node.path)
            direct_item = QTreeWidgetItem([_DIRECT_FILES_LABEL, "0", "-"])
            direct_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            direct_item.setData(0, _DIR_KEY_ROLE, dir_key)
            direct_item.setData(0, _ROOT_PATH_ROLE, "")
            direct_item.setToolTip(0, parent_node.path)
            direct_item.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
            direct_item.setCheckState(
                0,
                Qt.CheckState.Unchecked if dir_key in prev_unchecked else Qt.CheckState.Checked,
            )
            parent_item.addChild(direct_item)
            self._all_items.append(direct_item)
            self._item_meta.append((direct_item, parent_node, True))

        for child_node in parent_node.children:
            child_item = self._create_tree_item(child_node, root_path="", prev_unchecked=prev_unchecked)
            parent_item.addChild(child_item)
            self._populate_children(child_item, child_node, prev_unchecked)

    def _recompute_subtree_tristate(self, item: QTreeWidgetItem) -> Qt.CheckState:
        child_count = item.childCount()
        if child_count == 0:
            return item.checkState(0)
        states = [self._recompute_subtree_tristate(item.child(i)) for i in range(child_count)]
        if all(s == Qt.CheckState.Checked for s in states):
            new_state = Qt.CheckState.Checked
        elif all(s == Qt.CheckState.Unchecked for s in states):
            new_state = Qt.CheckState.Unchecked
        else:
            new_state = Qt.CheckState.PartiallyChecked
        item.setCheckState(0, new_state)
        return new_state

    def _propagate_down(self, item: QTreeWidgetItem, state: Qt.CheckState) -> None:
        for i in range(item.childCount()):
            child = item.child(i)
            child.setCheckState(0, state)
            self._propagate_down(child, state)

    def _propagate_up(self, item: QTreeWidgetItem) -> None:
        parent = item.parent()
        while parent is not None:
            child_states = [parent.child(i).checkState(0) for i in range(parent.childCount())]
            if all(s == Qt.CheckState.Checked for s in child_states):
                parent.setCheckState(0, Qt.CheckState.Checked)
            elif all(s == Qt.CheckState.Unchecked for s in child_states):
                parent.setCheckState(0, Qt.CheckState.Unchecked)
            else:
                parent.setCheckState(0, Qt.CheckState.PartiallyChecked)
            parent = parent.parent()

    def _on_tree_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._syncing_tree or column != 0:
            return
        state = item.checkState(0)
        if state == Qt.CheckState.PartiallyChecked:
            return
        self._syncing_tree = True
        try:
            self._propagate_down(item, state)
            self._propagate_up(item)
        finally:
            self._syncing_tree = False
        self._refresh_summary()

    def _on_tree_selection_changed(self) -> None:
        self.btn_remove_root.setEnabled(bool(self._current_selected_root_path()))

    def _current_selected_root_path(self) -> str:
        items = self.tree.selectedItems()
        if not items:
            return ""
        cur: Optional[QTreeWidgetItem] = items[0]
        while cur is not None:
            rp = str(cur.data(0, _ROOT_PATH_ROLE) or "")
            if rp:
                return rp
            cur = cur.parent()
        return ""

    def _on_add_folder_clicked(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "添加扫描文件夹", self._last_dir)
        if folder:
            self.add_folders([folder])

    def _on_remove_selected_root(self) -> None:
        target = self._current_selected_root_path()
        if not target:
            return
        target_key = _norm_key(target)
        prev_unchecked = self._capture_unchecked_dir_keys()
        self._root_folders = [r for r in self._root_folders if _norm_key(r) != target_key]
        self._rescan_and_rebuild(prev_unchecked)

    def _set_all_roots_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._syncing_tree = True
        try:
            for item in self._all_items:
                item.setCheckState(0, state)
        finally:
            self._syncing_tree = False
        self._refresh_summary()

    def _on_filter_changed(self) -> None:
        self._refresh_tree_counts()
        self._refresh_summary()

    def _refresh_tree_counts(self) -> None:
        enabled = self._enabled_format_groups()
        self._syncing_tree = True
        try:
            for item, node, direct_only in self._item_meta:
                if direct_only:
                    direct_files = node.direct_files(enabled)
                    counts: Dict[str, int] = {}
                    for f in direct_files:
                        counts[f.ext] = counts.get(f.ext, 0) + 1
                    item.setText(1, str(len(direct_files)))
                    item.setText(2, _format_ext_summary(counts))
                else:
                    total = node.total_files(enabled)
                    item.setText(1, str(total))
                    item.setText(2, _format_ext_summary(node.ext_counts(enabled)))
        finally:
            self._syncing_tree = False

    def _refresh_bom_candidates(self) -> None:
        cands = self._scan_result.bom_candidates
        prev_data = self.cb_bom.currentData()
        self.cb_bom.clear()
        for path in cands:
            display = f"{Path(path).name}  ({Path(path).parent.name})"
            self.cb_bom.addItem(display, path)
            idx = self.cb_bom.count() - 1
            self.cb_bom.setItemData(idx, path, Qt.ItemDataRole.ToolTipRole)

        has_bom = bool(cands)
        self.bom_container.setVisible(has_bom)
        if has_bom:
            if prev_data:
                for i in range(self.cb_bom.count()):
                    if self.cb_bom.itemData(i) == prev_data:
                        self.cb_bom.setCurrentIndex(i)
                        break
            self.cb_bom.setEnabled(self.chk_load_bom.isChecked())

    def _refresh_summary(self) -> None:
        selected_keys = self._selected_dir_keys()
        enabled = self._enabled_format_groups()
        files, dedup_removed = collect_selected_files(
            self._scan_result.roots,
            selected_keys,
            enabled_groups=enabled,
            dedup_across_folders=self.chk_dedup_across.isChecked(),
        )

        ext_counts: Dict[str, int] = {}
        for f in files:
            ext_counts[f.ext] = ext_counts.get(f.ext, 0) + 1
        ext_text = _format_ext_summary(ext_counts) if ext_counts else "无匹配图纸"

        parts = [
            f"已选 <b>{len(selected_keys)}</b> 个目录，共 <b>{len(files)}</b> 份图纸（{ext_text}）"
        ]
        if dedup_removed > 0:
            parts.append(f"跨文件夹同图号去重已跳过 {dedup_removed} 份")
        if self._scan_result.duplicate_same_dir_skipped > 0:
            parts.append(f"同目录重名去重 {self._scan_result.duplicate_same_dir_skipped} 份")
        if self._scan_result.skipped_junk_dirs or self._scan_result.skipped_junk_files:
            parts.append(
                f"已自动过滤垃圾目录 {self._scan_result.skipped_junk_dirs} 个 / 文件 {self._scan_result.skipped_junk_files} 个（__MACOSX / ._*）"
            )
        if not self._root_folders:
            parts = ["请点击【添加文件夹...】或直接拖入一个或多个包含蓝图/CAD图纸的目录。"]
        elif not self._scan_result.roots:
            parts.insert(0, "所选目录中未发现受支持的图纸文件")

        if self._existing_task_keys:
            selected_file_keys = {_norm_key(f.path) for f in files}
            outside_count = sum(1 for k in self._existing_task_keys if k not in selected_file_keys)
            if outside_count > 0:
                self.chk_replace_outside.setText(
                    f"清理列表中非本次所选的旧任务（将移除 {outside_count} 项，不删除磁盘文件）"
                )
            else:
                self.chk_replace_outside.setText(
                    "清理列表中非本次所选的旧任务（当前列表项均在本次所选范围内）"
                )

        self.lbl_summary.setText(" &nbsp;|&nbsp; ".join(parts))
        self.btn_confirm.setText(f"导入所选图纸 ({len(files)})")
        self.btn_confirm.setEnabled(len(files) > 0)
