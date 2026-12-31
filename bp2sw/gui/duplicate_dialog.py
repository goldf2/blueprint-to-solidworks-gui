"""Interactive dialog for reviewing duplicate drawings/models and applying quarantine or restore actions."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..config import canonicalize_path
from ..dedup import (
    DiskModelDuplicateGroup,
    DiskModelDuplicateReport,
    DiskModelFile,
    DuplicateGroup,
    DuplicateReport,
    RestoreQuarantineReport,
    list_quarantine_batches,
    restore_quarantine_batch,
)
from ..schemas import TaskRecord
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_NODE_META_ROLE = Qt.ItemDataRole.UserRole


def _format_file_size(size_bytes: int) -> str:
    n = max(0, int(size_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.2f} MB"


def _format_mtime_ns(mtime_ns: int) -> str:
    if mtime_ns <= 0:
        return "-"
    try:
        dt = datetime.datetime.fromtimestamp(mtime_ns / 1_000_000_000.0)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "-"


def _format_iso_display(raw_iso: str) -> str:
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


def _norm_disk_key(path: str) -> str:
    canon = canonicalize_path(path)
    if canon:
        return os.path.normcase(canon)
    return os.path.normcase(os.path.abspath(path)) if path else ""


class QuarantineRestoreDialog(QDialog):
    """Select one reversible quarantine batch to restore files back to their original locations."""

    def __init__(
        self,
        batches: Sequence[Dict[str, Any]],
        *,
        quarantine_root: Optional[Path | str] = None,
        open_folder_cb: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._batches: List[Dict[str, Any]] = [dict(b) for b in batches]
        self._quarantine_root: Optional[Path] = (
            Path(str(quarantine_root).strip())
            if quarantine_root is not None and str(quarantine_root).strip()
            else None
        )
        self._open_folder_cb = open_folder_cb
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")

        self.setWindowTitle("还原重复文件隔离批次")
        self.resize(740, 400)
        self._build_ui()

    def _build_ui(self) -> None:
        pal = self._palette
        root = QVBoxLayout(self)
        root.setSpacing(10)

        banner = QLabel(
            "请选择要还原的隔离批次。还原时将把文件移回原始路径；"
            "若原始位置已存在同名文件，将自动跳过绝不覆盖。"
        )
        banner.setObjectName("infoBanner")
        banner.setWordWrap(True)
        root.addWidget(banner)

        self.tbl = QTableWidget(len(self._batches), 5)
        self.tbl.setHorizontalHeaderLabels(["隔离批次", "隔离时间", "可还原 / 总计", "原始图纸", "3D / 工程图"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)

        for row_idx, info in enumerate(self._batches):
            b_name = str(info.get("batch_name") or "")
            created = _format_iso_display(str(info.get("created_at") or ""))
            restorable = int(info.get("restorable_count") or 0)
            total = int(info.get("total_count") or 0)
            src_cnt = int(info.get("source_count") or 0)
            mdl_cnt = int(info.get("model_count") or 0)

            it_name = QTableWidgetItem(b_name)
            it_name.setToolTip(str(info.get("batch_dir") or ""))
            self.tbl.setItem(row_idx, 0, it_name)
            self.tbl.setItem(row_idx, 1, QTableWidgetItem(created))
            self.tbl.setItem(row_idx, 2, QTableWidgetItem(f"{restorable} / {total}"))
            self.tbl.setItem(row_idx, 3, QTableWidgetItem(str(src_cnt)))
            self.tbl.setItem(row_idx, 4, QTableWidgetItem(str(mdl_cnt)))
        root.addWidget(self.tbl, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_open_dir = QPushButton("打开隔离区目录")
        self.btn_open_dir.setIconSize(QSize(14, 14))
        self.btn_open_dir.setIcon(
            make_icon("folder-open", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_open_dir.setEnabled(self._quarantine_root is not None)
        self.btn_open_dir.clicked.connect(self._on_open_dir)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_restore = QPushButton("还原所选批次")
        self.btn_restore.setObjectName("primaryBtn")
        self.btn_restore.setIconSize(QSize(14, 14))
        self.btn_restore.setIcon(
            make_icon("rotate-ccw", "#ffffff", disabled_color=pal.text_disabled, size=14)
        )
        self.btn_restore.setEnabled(bool(self._batches))
        self.btn_restore.clicked.connect(self.accept)

        btn_row.addWidget(self.btn_open_dir)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_restore)
        root.addLayout(btn_row)

        if self._batches:
            self.tbl.selectRow(0)
        self.tbl.itemSelectionChanged.connect(self._sync_btn)

    def _on_open_dir(self) -> None:
        if self._quarantine_root is None:
            return
        if not self._quarantine_root.exists():
            QMessageBox.information(
                self,
                "重复文件隔离区",
                f"隔离区目录尚未创建：\n{self._quarantine_root}",
            )
            return
        if callable(self._open_folder_cb):
            self._open_folder_cb(str(self._quarantine_root))
        else:
            try:
                os.startfile(str(self._quarantine_root))
            except OSError as exc:
                QMessageBox.warning(self, "无法打开目录", f"无法打开隔离区目录：\n{self._quarantine_root}\n\n{exc}")

    def _sync_btn(self) -> None:
        self.btn_restore.setEnabled(self.selected_batch() is not None)

    def selected_batch(self) -> Optional[Dict[str, Any]]:
        rows = self.tbl.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        if 0 <= idx < len(self._batches):
            return self._batches[idx]
        return None


def prompt_and_restore_quarantine_batch(
    parent: Optional[QWidget],
    quarantine_root: Path | str,
    *,
    palette: Optional[ThemePalette] = None,
    open_folder_cb: Optional[Callable[[str], None]] = None,
) -> Optional[RestoreQuarantineReport]:
    """Prompt the user to pick a quarantine batch and restore its files safely."""
    batches = list_quarantine_batches(quarantine_root)
    if not batches:
        QMessageBox.information(
            parent,
            "还原隔离批次",
            f"隔离区当前暂无可还原的隔离批次。\n\n隔离区路径：{quarantine_root}",
        )
        return None

    dlg = QuarantineRestoreDialog(
        batches,
        quarantine_root=quarantine_root,
        open_folder_cb=open_folder_cb,
        parent=parent,
        palette=palette,
    )
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None

    selected = dlg.selected_batch()
    if not selected:
        return None

    result = restore_quarantine_batch(str(selected.get("batch_dir") or ""))
    details: List[str] = [result.summary_line()]
    if result.skipped_conflict:
        samples = "\n".join(f"  - {orig}" for orig, _q in result.skipped_conflict[:5])
        details.append(f"\n以下原始路径已存在同名文件（已跳过未覆盖）：\n{samples}")
    if result.failed:
        samples = "\n".join(f"  - {p}: {reason}" for p, reason in result.failed[:5])
        details.append(f"\n以下条目还原失败或被安全策略拒绝：\n{samples}")

    msg_text = "\n".join(details)
    if result.failed or result.skipped_conflict:
        QMessageBox.warning(parent, "隔离批次还原结果", msg_text)
    else:
        QMessageBox.information(parent, "隔离批次还原完成", msg_text)
    return result


class DuplicateCheckDialog(QDialog):
    """Review duplicate drawings & on-disk 3D models/drawings, promote canonicals, and isolate or restore."""

    quarantine_restored = Signal(object)

    def __init__(
        self,
        report: DuplicateReport,
        task_map: Dict[str, TaskRecord],
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
        *,
        disk_model_report: Optional[DiskModelDuplicateReport] = None,
        quarantine_root: Optional[Path | str] = None,
        open_folder_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._task_map: Dict[str, TaskRecord] = dict(task_map)
        self._groups: List[DuplicateGroup] = [
            DuplicateGroup(
                group_id=g.group_id,
                match_tier=g.match_tier,
                match_label=g.match_label,
                match_key=g.match_key,
                canonical_task_id=g.canonical_task_id,
                member_task_ids=list(g.member_task_ids),
                duplicate_task_ids=[tid for tid in g.member_task_ids if tid != g.canonical_task_id],
            )
            for g in report.groups
        ]
        self._disk_report: DiskModelDuplicateReport = disk_model_report or DiskModelDuplicateReport()
        self._disk_groups: List[DiskModelDuplicateGroup] = [
            DiskModelDuplicateGroup(
                group_id=g.group_id,
                match_tier=g.match_tier,
                match_label=g.match_label,
                match_key=g.match_key,
                ext=g.ext,
                canonical_path=g.canonical_path,
                member_files=[
                    DiskModelFile(
                        path=f.path,
                        rel_display=f.rel_display,
                        drawing_no=f.drawing_no,
                        ext=f.ext,
                        size=f.size,
                        mtime_ns=f.mtime_ns,
                        file_md5=f.file_md5,
                        is_referenced_by_task=f.is_referenced_by_task,
                    )
                    for f in g.member_files
                ],
                duplicate_paths=[
                    f.path for f in g.member_files if _norm_disk_key(f.path) != _norm_disk_key(g.canonical_path)
                ],
            )
            for g in self._disk_report.groups
        ]
        self._quarantine_root: Optional[Path] = (
            Path(str(quarantine_root).strip())
            if quarantine_root is not None and str(quarantine_root).strip()
            else None
        )
        self._open_folder_cb = open_folder_cb

        if self._disk_groups:
            if self._groups:
                self._summary_text = f"{report.summary_line()}；{self._disk_report.summary_line()}"
            else:
                self._summary_text = self._disk_report.summary_line()
        else:
            self._summary_text = report.summary_line()

        self.selected_action: str = ""

        self.setWindowTitle("图纸查重与去重")
        self.resize(1040, 680)
        self._build_ui()
        self._populate_tree()
        self._populate_disk_tree()
        self._sync_action_states()
        if not self._groups and self._disk_groups:
            self.tabs.setCurrentIndex(1)

    def _build_ui(self) -> None:
        pal = self._palette
        root = QVBoxLayout(self)
        root.setSpacing(10)

        self.lbl_summary = QLabel(self._summary_text)
        self.lbl_summary.setObjectName("infoBanner")
        self.lbl_summary.setWordWrap(True)
        root.addWidget(self.lbl_summary)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, stretch=1)

        # --------------------------------------------------------------
        # Tab 1: Duplicate Drawings & Linked Models
        # --------------------------------------------------------------
        tab1 = QWidget()
        t1_lay = QVBoxLayout(tab1)
        t1_lay.setContentsMargins(10, 10, 10, 10)
        t1_lay.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        self.lbl_hint = QLabel(
            "每组自动保留价值最高的主本；选中成员行后可点击「设为本组主本」或右键调整主本。"
        )
        self.lbl_hint.setObjectName("mutedLabel")
        self.lbl_hint.setWordWrap(True)

        self.btn_set_canonical = QPushButton("设为本组主本")
        self.btn_set_canonical.setIconSize(QSize(14, 14))
        self.btn_set_canonical.setIcon(
            make_icon("check", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_set_canonical.setToolTip("将当前选中的成员行提升为所在重复组的保留主本")
        self.btn_set_canonical.setEnabled(False)
        self.btn_set_canonical.clicked.connect(self._on_promote_selected_clicked)

        top_row.addWidget(self.lbl_hint, stretch=1)
        top_row.addWidget(self.btn_set_canonical)
        t1_lay.addLayout(top_row)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(6)
        self.tree.setHeaderLabels(
            ["角色 / 分组", "匹配方式", "图号", "名称", "状态 (识图 / SW / 质检)", "来源路径"]
        )
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        hdr = self.tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(0, 145)
        self.tree.setColumnWidth(1, 130)
        self.tree.setColumnWidth(2, 115)
        self.tree.setColumnWidth(3, 125)
        self.tree.setColumnWidth(4, 195)
        self.tree.itemSelectionChanged.connect(self._on_tree_selection_changed)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        t1_lay.addWidget(self.tree, stretch=1)

        # Existing non-destructive task-list batch actions
        act_row_1 = QHBoxLayout()
        act_row_1.setSpacing(8)

        self.btn_reuse_and_uncheck = QPushButton("复用主本规格并取消勾选副本 (推荐)")
        self.btn_reuse_and_uncheck.setObjectName("primaryBtn")
        self.btn_reuse_and_uncheck.setIconSize(QSize(14, 14))
        self.btn_reuse_and_uncheck.setIcon(
            make_icon("copy", "#ffffff", disabled_color=pal.text_disabled, size=14)
        )
        self.btn_reuse_and_uncheck.setToolTip(
            "将主本有效识别规格复用到同组副本、打上「重复图纸」标记并取消勾选副本"
        )
        self.btn_reuse_and_uncheck.clicked.connect(lambda: self._choose_action("reuse_and_uncheck"))

        self.btn_uncheck_and_tag = QPushButton("仅取消勾选副本并打「重复图纸」标记")
        self.btn_uncheck_and_tag.setIconSize(QSize(14, 14))
        self.btn_uncheck_and_tag.setIcon(
            make_icon("tag", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_uncheck_and_tag.setToolTip(
            "不复制规格，仅取消勾选重复副本并添加「重复图纸」标签"
        )
        self.btn_uncheck_and_tag.clicked.connect(lambda: self._choose_action("uncheck_and_tag"))

        self.btn_remove_duplicates = QPushButton("移除重复副本 (保留主本·不删磁盘文件)")
        self.btn_remove_duplicates.setObjectName("dangerBtn")
        self.btn_remove_duplicates.setIconSize(QSize(14, 14))
        self.btn_remove_duplicates.setIcon(
            make_icon("trash", "#ffffff", disabled_color=pal.text_disabled, size=14)
        )
        self.btn_remove_duplicates.setToolTip(
            "仅从当前任务列表中移除重复副本，保留各组主本，不会删除磁盘上的任何文件"
        )
        self.btn_remove_duplicates.clicked.connect(lambda: self._choose_action("remove_duplicates"))

        act_row_1.addWidget(self.btn_reuse_and_uncheck)
        act_row_1.addWidget(self.btn_uncheck_and_tag)
        act_row_1.addWidget(self.btn_remove_duplicates)
        act_row_1.addStretch(1)
        t1_lay.addLayout(act_row_1)

        # Reversible quarantine group box
        self.grp_quarantine = QGroupBox("隔离重复文件（移入隔离区·可一键还原）")
        q_lay = QVBoxLayout(self.grp_quarantine)
        q_lay.setSpacing(6)

        q_row_1 = QHBoxLayout()
        q_row_1.setSpacing(16)
        self.chk_iso_sources = QCheckBox("隔离重复的原始图纸文件")
        self.chk_iso_sources.setChecked(True)
        self.chk_iso_sources.toggled.connect(self._sync_action_states)

        self.chk_iso_remove_tasks = QCheckBox("隔离后同时从任务列表移除重复副本")
        self.chk_iso_remove_tasks.setChecked(True)

        q_row_1.addWidget(self.chk_iso_sources)
        q_row_1.addWidget(self.chk_iso_remove_tasks)
        q_row_1.addStretch(1)
        q_lay.addLayout(q_row_1)

        q_row_2 = QHBoxLayout()
        q_row_2.setSpacing(12)
        self.chk_iso_models = QCheckBox(
            "隔离已重复创建的 3D 模型与工程图 (.SLDPRT/.STEP/.SLDDRW/.pdf/.dwg)"
        )
        self.chk_iso_models.setChecked(True)
        self.chk_iso_models.toggled.connect(self._sync_action_states)

        self.btn_quarantine_duplicates = QPushButton("移入隔离区 (可还原)")
        self.btn_quarantine_duplicates.setObjectName("primaryBtn")
        self.btn_quarantine_duplicates.setIconSize(QSize(14, 14))
        self.btn_quarantine_duplicates.setIcon(
            make_icon("package", "#ffffff", disabled_color=pal.text_disabled, size=14)
        )
        self.btn_quarantine_duplicates.setToolTip(
            "将重复副本对应的原始图纸和/或已生成的 3D 模型与工程图安全移入隔离区（严格保护主本及共享文件，支持一键还原）"
        )
        self.btn_quarantine_duplicates.clicked.connect(
            lambda: self._choose_action("quarantine_duplicates")
        )

        q_row_2.addWidget(self.chk_iso_models, stretch=1)
        q_row_2.addWidget(self.btn_quarantine_duplicates)
        q_lay.addLayout(q_row_2)

        t1_lay.addWidget(self.grp_quarantine)

        tab1_label = (
            f"重复图纸与关联模型 ({len(self._groups)})"
            if self._groups
            else "重复图纸与关联模型"
        )
        self.tabs.addTab(tab1, tab1_label)

        # --------------------------------------------------------------
        # Tab 2: On-Disk Duplicate 3D Models & Engineering Drawings
        # --------------------------------------------------------------
        tab2 = QWidget()
        t2_lay = QVBoxLayout(tab2)
        t2_lay.setContentsMargins(10, 10, 10, 10)
        t2_lay.setSpacing(8)

        disk_top_row = QHBoxLayout()
        disk_top_row.setSpacing(8)

        self.lbl_disk_hint = QLabel(
            "扫描输出目录中已生成的重复 3D 模型与工程图；选中成员行后可点击「设为本组保留模型」或右键调整保留文件。"
        )
        self.lbl_disk_hint.setObjectName("mutedLabel")
        self.lbl_disk_hint.setWordWrap(True)

        self.btn_set_disk_canonical = QPushButton("设为本组保留模型")
        self.btn_set_disk_canonical.setIconSize(QSize(14, 14))
        self.btn_set_disk_canonical.setIcon(
            make_icon("check", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_set_disk_canonical.setToolTip("将当前选中的文件提升为所在重复组的保留模型")
        self.btn_set_disk_canonical.setEnabled(False)
        self.btn_set_disk_canonical.clicked.connect(self._on_promote_disk_selected_clicked)

        disk_top_row.addWidget(self.lbl_disk_hint, stretch=1)
        disk_top_row.addWidget(self.btn_set_disk_canonical)
        t2_lay.addLayout(disk_top_row)

        self.disk_tree = QTreeWidget()
        self.disk_tree.setColumnCount(6)
        self.disk_tree.setHeaderLabels(
            ["角色 / 分组", "匹配方式", "图号 / 键", "类型", "修改时间 / 大小", "文件路径"]
        )
        self.disk_tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.disk_tree.setAlternatingRowColors(True)
        self.disk_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        dhdr = self.disk_tree.header()
        dhdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.disk_tree.setColumnWidth(0, 145)
        self.disk_tree.setColumnWidth(1, 145)
        self.disk_tree.setColumnWidth(2, 125)
        self.disk_tree.setColumnWidth(3, 110)
        self.disk_tree.setColumnWidth(4, 165)
        self.disk_tree.itemSelectionChanged.connect(self._on_disk_tree_selection_changed)
        self.disk_tree.customContextMenuRequested.connect(self._on_disk_tree_context_menu)
        t2_lay.addWidget(self.disk_tree, stretch=1)

        disk_act_row = QHBoxLayout()
        disk_act_row.setSpacing(8)
        q_hint_text = (
            f"隔离区目录：{self._quarantine_root}"
            if self._quarantine_root is not None
            else "隔离区目录将在执行隔离时自动创建"
        )
        self.lbl_disk_quarantine_hint = QLabel(q_hint_text)
        self.lbl_disk_quarantine_hint.setObjectName("mutedLabel")
        self.lbl_disk_quarantine_hint.setWordWrap(True)

        self.btn_quarantine_disk_models = QPushButton("隔离重复 3D 模型与工程图 (移入隔离区)")
        self.btn_quarantine_disk_models.setObjectName("primaryBtn")
        self.btn_quarantine_disk_models.setIconSize(QSize(14, 14))
        self.btn_quarantine_disk_models.setIcon(
            make_icon("package", "#ffffff", disabled_color=pal.text_disabled, size=14)
        )
        self.btn_quarantine_disk_models.setToolTip(
            "将各组除保留模型以外的重复 3D 模型与工程图文件移入隔离区，随时可一键还原"
        )
        self.btn_quarantine_disk_models.clicked.connect(
            lambda: self._choose_action("quarantine_disk_models")
        )

        disk_act_row.addWidget(self.lbl_disk_quarantine_hint, stretch=1)
        disk_act_row.addWidget(self.btn_quarantine_disk_models)
        t2_lay.addLayout(disk_act_row)

        tab2_label = (
            f"已建重复 3D 模型与工程图 ({len(self._disk_groups)})"
            if self._disk_groups
            else "已建重复 3D 模型与工程图"
        )
        self.tabs.addTab(tab2, tab2_label)

        # --------------------------------------------------------------
        # Shared bottom bar
        # --------------------------------------------------------------
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)

        self.btn_filter_in_main = QPushButton("在主列表筛选查看")
        self.btn_filter_in_main.setIconSize(QSize(14, 14))
        self.btn_filter_in_main.setIcon(
            make_icon("blueprint", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_filter_in_main.setToolTip("关闭对话框并在主任务列表中切换到「疑似重复图纸」视图")
        self.btn_filter_in_main.clicked.connect(lambda: self._choose_action("filter_in_main"))

        self.btn_open_quarantine = QPushButton("打开隔离区目录")
        self.btn_open_quarantine.setIconSize(QSize(14, 14))
        self.btn_open_quarantine.setIcon(
            make_icon("folder-open", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_open_quarantine.setToolTip("在系统文件资源管理器中打开重复文件隔离区目录")
        self.btn_open_quarantine.clicked.connect(self._on_open_quarantine_clicked)

        self.btn_restore_quarantine = QPushButton("还原隔离批次...")
        self.btn_restore_quarantine.setIconSize(QSize(14, 14))
        self.btn_restore_quarantine.setIcon(
            make_icon("rotate-ccw", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_restore_quarantine.setToolTip("选择历史隔离批次并将已隔离的文件还原回原始路径")
        self.btn_restore_quarantine.clicked.connect(self._on_restore_quarantine_clicked)

        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)

        bottom_row.addWidget(self.btn_filter_in_main)
        bottom_row.addWidget(self.btn_open_quarantine)
        bottom_row.addWidget(self.btn_restore_quarantine)
        bottom_row.addStretch(1)
        bottom_row.addWidget(self.btn_close)
        root.addLayout(bottom_row)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def resolved_groups(self) -> List[DuplicateGroup]:
        """Return resolved DuplicateGroup list reflecting any canonical master promotions."""
        return [
            DuplicateGroup(
                group_id=g.group_id,
                match_tier=g.match_tier,
                match_label=g.match_label,
                match_key=g.match_key,
                canonical_task_id=g.canonical_task_id,
                member_task_ids=list(g.member_task_ids),
                duplicate_task_ids=[tid for tid in g.member_task_ids if tid != g.canonical_task_id],
            )
            for g in self._groups
        ]

    def resolved_disk_model_groups(self) -> List[DiskModelDuplicateGroup]:
        """Return resolved DiskModelDuplicateGroup list reflecting any Tab 2 canonical promotions."""
        return [
            DiskModelDuplicateGroup(
                group_id=g.group_id,
                match_tier=g.match_tier,
                match_label=g.match_label,
                match_key=g.match_key,
                ext=g.ext,
                canonical_path=g.canonical_path,
                member_files=[
                    DiskModelFile(
                        path=f.path,
                        rel_display=f.rel_display,
                        drawing_no=f.drawing_no,
                        ext=f.ext,
                        size=f.size,
                        mtime_ns=f.mtime_ns,
                        file_md5=f.file_md5,
                        is_referenced_by_task=f.is_referenced_by_task,
                    )
                    for f in g.member_files
                ],
                duplicate_paths=[
                    f.path
                    for f in g.member_files
                    if _norm_disk_key(f.path) != _norm_disk_key(g.canonical_path)
                ],
            )
            for g in self._disk_groups
        ]

    def quarantine_options(self) -> Tuple[bool, bool, bool]:
        """Return `(isolate_sources, isolate_models, remove_tasks)` selected in Tab 1."""
        return (
            self.chk_iso_sources.isChecked(),
            self.chk_iso_models.isChecked(),
            self.chk_iso_remove_tasks.isChecked(),
        )

    def set_group_canonical(self, group_idx: int, task_id: str) -> bool:
        """Promote `task_id` to canonical master for `self._groups[group_idx]` and refresh the tree."""
        if group_idx < 0 or group_idx >= len(self._groups):
            return False
        grp = self._groups[group_idx]
        if task_id not in grp.member_task_ids:
            return False
        ordered_members = [task_id] + [tid for tid in grp.member_task_ids if tid != task_id]
        grp.canonical_task_id = task_id
        grp.member_task_ids = ordered_members
        grp.duplicate_task_ids = [tid for tid in ordered_members if tid != task_id]
        self._populate_tree(select_target=(group_idx, task_id))
        return True

    def set_disk_group_canonical(self, group_idx: int, path: str) -> bool:
        """Promote `path` to canonical retained model for `self._disk_groups[group_idx]`."""
        if group_idx < 0 or group_idx >= len(self._disk_groups):
            return False
        grp = self._disk_groups[group_idx]
        target_norm = _norm_disk_key(path)
        matched_file: Optional[DiskModelFile] = None
        for f in grp.member_files:
            if f.path == path or (_norm_disk_key(f.path) == target_norm and target_norm):
                matched_file = f
                break
        if matched_file is None:
            return False
        ordered = [matched_file] + [f for f in grp.member_files if f is not matched_file]
        grp.canonical_path = matched_file.path
        grp.member_files = ordered
        grp.duplicate_paths = [f.path for f in ordered[1:]]
        self._populate_disk_tree(select_target=(group_idx, matched_file.path))
        return True

    # ------------------------------------------------------------------
    # State Synchronization
    # ------------------------------------------------------------------
    def _sync_action_states(self) -> None:
        has_task_groups = bool(self._groups)
        has_disk_groups = bool(self._disk_groups)
        has_q_root = self._quarantine_root is not None

        self.btn_reuse_and_uncheck.setEnabled(has_task_groups)
        self.btn_uncheck_and_tag.setEnabled(has_task_groups)
        self.btn_remove_duplicates.setEnabled(has_task_groups)
        self.btn_filter_in_main.setEnabled(has_task_groups)

        any_iso_checked = self.chk_iso_sources.isChecked() or self.chk_iso_models.isChecked()
        self.btn_quarantine_duplicates.setEnabled(has_task_groups and any_iso_checked)
        self.btn_quarantine_disk_models.setEnabled(has_disk_groups)
        self.btn_open_quarantine.setEnabled(has_q_root)
        self.btn_restore_quarantine.setEnabled(has_q_root)

        if has_q_root and self._quarantine_root is not None:
            batches = list_quarantine_batches(self._quarantine_root)
            if batches:
                self.btn_restore_quarantine.setToolTip(
                    f"当前隔离区共有 {len(batches)} 个历史批次可查看或还原"
                )
            else:
                self.btn_restore_quarantine.setToolTip("当前隔离区暂无历史批次")

    # ------------------------------------------------------------------
    # Tab 1 Tree Rendering & Interaction
    # ------------------------------------------------------------------
    def _populate_tree(self, select_target: Optional[Tuple[int, str]] = None) -> None:
        pal = self._palette
        ok_bg = QBrush(QColor(pal.badge_ok_bg))
        ok_fg = QBrush(QColor(pal.badge_ok_fg))
        warn_bg = QBrush(QColor(pal.badge_warn_bg))
        warn_fg = QBrush(QColor(pal.badge_warn_fg))

        target_item: Optional[QTreeWidgetItem] = None
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            for g_idx, grp in enumerate(self._groups):
                key_display = (
                    f"{grp.match_key[:12]}..."
                    if grp.match_tier == "exact_md5" and len(grp.match_key) > 12
                    else grp.match_key
                )
                grp_item = QTreeWidgetItem(
                    [
                        f"重复组 #{g_idx + 1} ({len(grp.member_task_ids)} 项)",
                        grp.match_label,
                        key_display,
                        "",
                        "",
                        "",
                    ]
                )
                grp_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                grp_item.setData(0, _NODE_META_ROLE, ("group", g_idx, ""))
                grp_item.setToolTip(2, f"匹配键: {grp.match_key}")
                bold_font = QFont(grp_item.font(0))
                bold_font.setBold(True)
                grp_item.setFont(0, bold_font)
                self.tree.addTopLevelItem(grp_item)

                for tid in grp.member_task_ids:
                    t = self._task_map.get(tid)
                    is_master = tid == grp.canonical_task_id
                    role_text = "主本 (保留)" if is_master else "重复副本"
                    if t is not None:
                        raw_src = (t.source_path or t.image_path or "").strip()
                        dno_text = (t.drawing_number or "").strip() or "-"
                        name_text = (t.part_name or "").strip() or (Path(raw_src).stem if raw_src else "-")
                        status_text = f"{t.analyze_status} / {t.sw_status} / {t.qa_status}"
                        path_text = raw_src or "-"
                    else:
                        dno_text = tid
                        name_text = "-"
                        status_text = "-"
                        path_text = "-"

                    child = QTreeWidgetItem(
                        [
                            role_text,
                            grp.match_label,
                            dno_text,
                            name_text,
                            status_text,
                            path_text,
                        ]
                    )
                    child.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    child.setData(0, _NODE_META_ROLE, ("member", g_idx, tid))
                    child.setToolTip(5, path_text)
                    if is_master:
                        child_font = QFont(child.font(0))
                        child_font.setBold(True)
                        child.setFont(0, child_font)
                        child.setBackground(0, ok_bg)
                        child.setForeground(0, ok_fg)
                    else:
                        child.setBackground(0, warn_bg)
                        child.setForeground(0, warn_fg)
                    grp_item.addChild(child)

                    if select_target is not None and select_target == (g_idx, tid):
                        target_item = child

                grp_item.setExpanded(True)

            if target_item is not None:
                self.tree.setCurrentItem(target_item)
                target_item.setSelected(True)
        finally:
            self.tree.blockSignals(False)

        self._on_tree_selection_changed()

    def _selected_member_meta(self) -> Optional[Tuple[int, str]]:
        item = self.tree.currentItem()
        if item is None:
            items = self.tree.selectedItems()
            item = items[0] if items else None
        if item is None:
            return None
        meta = item.data(0, _NODE_META_ROLE)
        if not isinstance(meta, tuple) or len(meta) != 3:
            return None
        kind, g_idx, tid = meta
        if kind != "member" or not isinstance(g_idx, int) or not isinstance(tid, str) or not tid:
            return None
        return g_idx, tid

    def _on_tree_selection_changed(self) -> None:
        self.btn_set_canonical.setEnabled(self._selected_member_meta() is not None)

    def _on_promote_selected_clicked(self) -> None:
        meta = self._selected_member_meta()
        if meta is None:
            return
        g_idx, tid = meta
        self.set_group_canonical(g_idx, tid)

    def _build_item_context_menu(self, item: Optional[QTreeWidgetItem]) -> Optional[QMenu]:
        if item is None:
            return None
        meta = item.data(0, _NODE_META_ROLE)
        if not isinstance(meta, tuple) or len(meta) != 3:
            return None
        kind, g_idx, tid = meta
        if kind != "member" or not isinstance(g_idx, int) or not isinstance(tid, str) or not tid:
            return None
        menu = QMenu(self)
        act_promote = menu.addAction("设为本组主本")
        act_promote.triggered.connect(
            lambda _checked=False, idx=g_idx, target_id=tid: self.set_group_canonical(idx, target_id)
        )
        return menu

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        menu = self._build_item_context_menu(item)
        if menu is not None:
            menu.exec(self.tree.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------
    # Tab 2 Tree Rendering & Interaction
    # ------------------------------------------------------------------
    def _populate_disk_tree(self, select_target: Optional[Tuple[int, str]] = None) -> None:
        pal = self._palette
        ok_bg = QBrush(QColor(pal.badge_ok_bg))
        ok_fg = QBrush(QColor(pal.badge_ok_fg))
        warn_bg = QBrush(QColor(pal.badge_warn_bg))
        warn_fg = QBrush(QColor(pal.badge_warn_fg))

        target_item: Optional[QTreeWidgetItem] = None
        self.disk_tree.blockSignals(True)
        try:
            self.disk_tree.clear()
            for g_idx, grp in enumerate(self._disk_groups):
                key_display = (
                    f"{grp.match_key[:12]}..."
                    if grp.match_tier == "exact_md5" and len(grp.match_key) > 12
                    else grp.match_key
                )
                grp_item = QTreeWidgetItem(
                    [
                        f"模型组 #{g_idx + 1} ({len(grp.member_files)} 项)",
                        grp.match_label,
                        key_display,
                        grp.ext.upper().lstrip("."),
                        "",
                        "",
                    ]
                )
                grp_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                grp_item.setData(0, _NODE_META_ROLE, ("disk_group", g_idx, ""))
                grp_item.setToolTip(2, f"匹配键: {grp.match_key}")
                bold_font = QFont(grp_item.font(0))
                bold_font.setBold(True)
                grp_item.setFont(0, bold_font)
                self.disk_tree.addTopLevelItem(grp_item)

                canon_norm = _norm_disk_key(grp.canonical_path)
                for mf in grp.member_files:
                    is_master = _norm_disk_key(mf.path) == canon_norm
                    role_text = "保留模型 (主本)" if is_master else "重复文件"
                    ext_label = mf.ext.upper().lstrip(".")
                    if mf.is_referenced_by_task:
                        ext_label = f"{ext_label} (任务引用)"
                    meta_text = f"{_format_mtime_ns(mf.mtime_ns)} / {_format_file_size(mf.size)}"
                    child = QTreeWidgetItem(
                        [
                            role_text,
                            grp.match_label,
                            mf.drawing_no or "-",
                            ext_label,
                            meta_text,
                            mf.path,
                        ]
                    )
                    child.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    child.setData(0, _NODE_META_ROLE, ("disk_member", g_idx, mf.path))
                    child.setToolTip(5, f"{mf.rel_display}\n{mf.path}")
                    if is_master:
                        child_font = QFont(child.font(0))
                        child_font.setBold(True)
                        child.setFont(0, child_font)
                        child.setBackground(0, ok_bg)
                        child.setForeground(0, ok_fg)
                    else:
                        child.setBackground(0, warn_bg)
                        child.setForeground(0, warn_fg)
                    grp_item.addChild(child)

                    if select_target is not None and select_target == (g_idx, mf.path):
                        target_item = child

                grp_item.setExpanded(True)

            if target_item is not None:
                self.disk_tree.setCurrentItem(target_item)
                target_item.setSelected(True)
        finally:
            self.disk_tree.blockSignals(False)

        self._on_disk_tree_selection_changed()

    def _selected_disk_member_meta(self) -> Optional[Tuple[int, str]]:
        item = self.disk_tree.currentItem()
        if item is None:
            items = self.disk_tree.selectedItems()
            item = items[0] if items else None
        if item is None:
            return None
        meta = item.data(0, _NODE_META_ROLE)
        if not isinstance(meta, tuple) or len(meta) != 3:
            return None
        kind, g_idx, fpath = meta
        if kind != "disk_member" or not isinstance(g_idx, int) or not isinstance(fpath, str) or not fpath:
            return None
        return g_idx, fpath

    def _on_disk_tree_selection_changed(self) -> None:
        self.btn_set_disk_canonical.setEnabled(self._selected_disk_member_meta() is not None)

    def _on_promote_disk_selected_clicked(self) -> None:
        meta = self._selected_disk_member_meta()
        if meta is None:
            return
        g_idx, fpath = meta
        self.set_disk_group_canonical(g_idx, fpath)

    def _build_disk_item_context_menu(self, item: Optional[QTreeWidgetItem]) -> Optional[QMenu]:
        if item is None:
            return None
        meta = item.data(0, _NODE_META_ROLE)
        if not isinstance(meta, tuple) or len(meta) != 3:
            return None
        kind, g_idx, fpath = meta
        if kind != "disk_member" or not isinstance(g_idx, int) or not isinstance(fpath, str) or not fpath:
            return None
        menu = QMenu(self)
        act_promote = menu.addAction("设为本组保留模型")
        act_promote.triggered.connect(
            lambda _checked=False, idx=g_idx, target_path=fpath: self.set_disk_group_canonical(idx, target_path)
        )
        return menu

    def _on_disk_tree_context_menu(self, pos: QPoint) -> None:
        item = self.disk_tree.itemAt(pos)
        menu = self._build_disk_item_context_menu(item)
        if menu is not None:
            menu.exec(self.disk_tree.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------
    # Shared Quarantine & Action Handlers
    # ------------------------------------------------------------------
    def _on_open_quarantine_clicked(self) -> None:
        if self._quarantine_root is None:
            return
        if not self._quarantine_root.exists():
            QMessageBox.information(
                self,
                "重复文件隔离区",
                f"当前尚未产生隔离文件，隔离区目录将在首次隔离后自动创建：\n{self._quarantine_root}",
            )
            return
        if callable(self._open_folder_cb):
            self._open_folder_cb(str(self._quarantine_root))
        else:
            try:
                os.startfile(str(self._quarantine_root))
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    "无法打开目录",
                    f"无法打开隔离区目录：\n{self._quarantine_root}\n\n{exc}",
                )

    def _on_restore_quarantine_clicked(self) -> None:
        if self._quarantine_root is None:
            return
        res = prompt_and_restore_quarantine_batch(
            self,
            self._quarantine_root,
            palette=self._palette,
            open_folder_cb=self._open_folder_cb,
        )
        if res is not None:
            self._sync_action_states()
            self.quarantine_restored.emit(res)

    def _choose_action(self, action: str) -> None:
        self.selected_action = action
        self.accept()
