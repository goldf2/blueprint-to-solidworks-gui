"""Interactive dialog for reviewing 3-tier duplicate drawings and applying deduplication actions."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..dedup import DuplicateGroup, DuplicateReport
from ..schemas import TaskRecord
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_NODE_META_ROLE = Qt.ItemDataRole.UserRole


class DuplicateCheckDialog(QDialog):
    """Review duplicate drawing clusters, optionally promote canonical masters, and pick an action."""

    def __init__(
        self,
        report: DuplicateReport,
        task_map: Dict[str, TaskRecord],
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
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
        self._summary_text: str = report.summary_line()
        self.selected_action: str = ""

        self.setWindowTitle("图纸查重与去重")
        self.resize(980, 620)
        self._build_ui()
        self._populate_tree()

    def _build_ui(self) -> None:
        pal = self._palette
        root = QVBoxLayout(self)
        root.setSpacing(10)

        self.lbl_summary = QLabel(self._summary_text)
        self.lbl_summary.setObjectName("infoBanner")
        self.lbl_summary.setWordWrap(True)
        root.addWidget(self.lbl_summary)

        # Toolbar row above tree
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
        root.addLayout(top_row)

        # Duplicate group tree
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
        root.addWidget(self.tree, stretch=1)

        # Action row 1: primary batch actions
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
        root.addLayout(act_row_1)

        # Action row 2: filter & close
        act_row_2 = QHBoxLayout()
        act_row_2.setSpacing(8)

        self.btn_filter_in_main = QPushButton("在主列表筛选查看")
        self.btn_filter_in_main.setIconSize(QSize(14, 14))
        self.btn_filter_in_main.setIcon(
            make_icon("blueprint", pal.text_secondary, disabled_color=pal.text_disabled, size=14)
        )
        self.btn_filter_in_main.setToolTip("关闭对话框并在主任务列表中切换到「疑似重复图纸」视图")
        self.btn_filter_in_main.clicked.connect(lambda: self._choose_action("filter_in_main"))

        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)

        act_row_2.addWidget(self.btn_filter_in_main)
        act_row_2.addStretch(1)
        act_row_2.addWidget(self.btn_close)
        root.addLayout(act_row_2)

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

    # ------------------------------------------------------------------
    # Tree Rendering & Interaction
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

    def _choose_action(self, action: str) -> None:
        self.selected_action = action
        self.accept()
