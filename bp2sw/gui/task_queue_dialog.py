"""Non-modal Unified Task Queue Manager dialog for AI, SolidWorks, and Visual QA jobs."""

from __future__ import annotations

from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QItemSelectionModel, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..task_queue import QueueEntryView
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_STAGE_LABELS = {
    "ai": "识图",
    "sw": "SW建模",
    "qa": "视觉质检",
}
_FILTER_TO_KIND = {
    "全部": None,
    "识图": "ai",
    "SW建模": "sw",
    "视觉质检": "qa",
}
_HEADERS = ["#", "状态", "阶段", "图号", "名称", "部件分组", "自动挡档位 / 说明"]


class TaskQueueDialog(QDialog):
    """Live non-modal view over active and queued AI / SW / QA tasks."""

    pause_toggled = Signal()
    promote_requested = Signal(list)
    move_requested = Signal(str, str, int)
    remove_requested = Signal(list)
    sort_complexity_requested = Signal(bool)
    clear_waiting_requested = Signal()
    stop_all_requested = Signal()
    locate_task_requested = Signal(str)

    def __init__(
        self,
        snapshot_provider: Callable[[], Tuple[List[QueueEntryView], bool]],
        palette: Optional[ThemePalette] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._snapshot_provider = snapshot_provider
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._is_paused: bool = False
        self._visible_entries: List[QueueEntryView] = []

        self.setWindowTitle("统一任务队列管理器")
        self.setModal(False)
        self.resize(940, 520)
        self.setMinimumSize(720, 360)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # Top summary & stage filter bar
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.lbl_summary = QLabel("运行中: 0  |  等待排队: 0  |  状态: 运行中")
        self.lbl_summary.setObjectName("queueSummaryLabel")
        top_row.addWidget(self.lbl_summary, stretch=1)

        top_row.addWidget(QLabel("阶段筛选:"))
        self.cmb_stage = QComboBox()
        self.cmb_stage.addItems(["全部", "识图", "SW建模", "视觉质检"])
        self.cmb_stage.setFixedWidth(120)
        self.cmb_stage.currentTextChanged.connect(lambda _txt: self.refresh_queue())
        top_row.addWidget(self.cmb_stage)
        root.addLayout(top_row)

        # Action toolbar
        act_row = QHBoxLayout()
        act_row.setSpacing(6)

        self.btn_pause_resume = QPushButton("暂停队列")
        self.btn_pause_resume.setIconSize(QSize(14, 14))
        self.btn_pause_resume.setToolTip("暂停或恢复从等待队列派发新任务（不会中断正在运行中的任务）")
        self.btn_pause_resume.clicked.connect(self.pause_toggled.emit)
        act_row.addWidget(self.btn_pause_resume)

        self.btn_promote = QPushButton("置顶优先")
        self.btn_promote.setIconSize(QSize(14, 14))
        self.btn_promote.setToolTip("将选中的等待排队任务移到队首优先执行")
        self.btn_promote.clicked.connect(self._on_promote_clicked)
        act_row.addWidget(self.btn_promote)

        self.btn_move_up = QPushButton("上移")
        self.btn_move_up.setIconSize(QSize(14, 14))
        self.btn_move_up.setToolTip("将选中的单个等待排队任务向前移动一位")
        self.btn_move_up.clicked.connect(lambda: self._on_move_clicked(-1))
        act_row.addWidget(self.btn_move_up)

        self.btn_move_down = QPushButton("下移")
        self.btn_move_down.setIconSize(QSize(14, 14))
        self.btn_move_down.setToolTip("将选中的单个等待排队任务向后移动一位")
        self.btn_move_down.clicked.connect(lambda: self._on_move_clicked(1))
        act_row.addWidget(self.btn_move_down)

        self.btn_sort_simple = QPushButton("由简到难排序")
        self.btn_sort_simple.setIconSize(QSize(14, 14))
        self.btn_sort_simple.setToolTip("按复杂度评分升序重排等待队列，先完成简单件")
        self.btn_sort_simple.clicked.connect(lambda: self.sort_complexity_requested.emit(True))
        act_row.addWidget(self.btn_sort_simple)

        self.btn_remove = QPushButton("移出队列")
        self.btn_remove.setIconSize(QSize(14, 14))
        self.btn_remove.setToolTip("从等待队列移出选中项并恢复原状态")
        self.btn_remove.clicked.connect(self._on_remove_clicked)
        act_row.addWidget(self.btn_remove)

        act_row.addStretch(1)

        self.btn_clear_waiting = QPushButton("清空等待")
        self.btn_clear_waiting.setIconSize(QSize(14, 14))
        self.btn_clear_waiting.setToolTip("清空所有等待排队任务，不中断当前运行中任务")
        self.btn_clear_waiting.clicked.connect(self.clear_waiting_requested.emit)
        act_row.addWidget(self.btn_clear_waiting)

        self.btn_stop_all = QPushButton("全部停止")
        self.btn_stop_all.setObjectName("dangerBtn")
        self.btn_stop_all.setIconSize(QSize(14, 14))
        self.btn_stop_all.setToolTip("终止在途识图/质检子进程并清空所有等待队列")
        self.btn_stop_all.clicked.connect(self.stop_all_requested.emit)
        act_row.addWidget(self.btn_stop_all)

        root.addLayout(act_row)

        # Table
        self.tbl = QTableWidget(0, len(_HEADERS))
        self.tbl.setHorizontalHeaderLabels(_HEADERS)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setShowGrid(False)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.itemSelectionChanged.connect(self._update_action_buttons)
        self.tbl.cellDoubleClicked.connect(self._on_cell_double_clicked)
        root.addWidget(self.tbl, stretch=1)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(1000)
        self._refresh_timer.timeout.connect(self.refresh_queue)

        self.apply_theme(self._palette)
        self.refresh_queue()

    def _selected_entries(self) -> List[QueueEntryView]:
        rows = sorted({idx.row() for idx in self.tbl.selectionModel().selectedRows()})
        return [
            self._visible_entries[r]
            for r in rows
            if 0 <= r < len(self._visible_entries)
        ]

    def _update_action_buttons(self) -> None:
        selected = self._selected_entries()
        queued_sel = [e for e in selected if e.state == "queued"]
        only_running = bool(selected) and not queued_sel
        can_multi_queued = bool(queued_sel)
        can_single_move = len(selected) == 1 and selected[0].state == "queued"

        self.btn_promote.setEnabled(can_multi_queued)
        self.btn_remove.setEnabled(can_multi_queued)
        self.btn_move_up.setEnabled(can_single_move)
        self.btn_move_down.setEnabled(can_single_move)

        if only_running:
            msg = "运行中的任务不可调整顺序或移出等待队列"
            self.btn_promote.setToolTip(msg)
            self.btn_remove.setToolTip(msg)
            self.btn_move_up.setToolTip(msg)
            self.btn_move_down.setToolTip(msg)
        else:
            self.btn_promote.setToolTip("将选中的等待排队任务移到队首优先执行")
            self.btn_remove.setToolTip("从等待队列移出选中项并恢复原状态")
            self.btn_move_up.setToolTip("将选中的单个等待排队任务向前移动一位")
            self.btn_move_down.setToolTip("将选中的单个等待排队任务向后移动一位")

        has_waiting = any(e.state == "queued" for e in self._visible_entries)
        self.btn_sort_simple.setEnabled(has_waiting)
        self.btn_clear_waiting.setEnabled(has_waiting)

    def _on_promote_clicked(self) -> None:
        items = [(e.kind, e.task_id) for e in self._selected_entries() if e.state == "queued"]
        if items:
            self.promote_requested.emit(items)

    def _on_move_clicked(self, delta: int) -> None:
        selected = self._selected_entries()
        if len(selected) == 1 and selected[0].state == "queued":
            self.move_requested.emit(selected[0].kind, selected[0].task_id, int(delta))

    def _on_remove_clicked(self) -> None:
        items = [(e.kind, e.task_id) for e in self._selected_entries() if e.state == "queued"]
        if items:
            self.remove_requested.emit(items)

    def _on_cell_double_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._visible_entries):
            tid = self._visible_entries[row].task_id
            if tid:
                self.locate_task_requested.emit(tid)

    def _refresh_icons(self) -> None:
        p = self._palette
        fg = p.text_secondary
        dis = p.text_disabled
        white = "#ffffff"
        pause_icon = "play" if self._is_paused else "pause"
        self.btn_pause_resume.setIcon(make_icon(pause_icon, fg, disabled_color=dis, size=14))
        self.btn_promote.setIcon(make_icon("arrow-up-to-line", fg, disabled_color=dis, size=14))
        self.btn_move_up.setIcon(make_icon("arrow-up", fg, disabled_color=dis, size=14))
        self.btn_move_down.setIcon(make_icon("arrow-down", fg, disabled_color=dis, size=14))
        self.btn_sort_simple.setIcon(make_icon("list-ordered", fg, disabled_color=dis, size=14))
        self.btn_remove.setIcon(make_icon("trash", fg, disabled_color=dis, size=14))
        self.btn_clear_waiting.setIcon(make_icon("ban", fg, disabled_color=dis, size=14))
        self.btn_stop_all.setIcon(make_icon("stop", white, disabled_color=dis, size=14))

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._refresh_icons()
        self.refresh_queue()

    @staticmethod
    def _format_detail(entry: QueueEntryView) -> str:
        parts: List[str] = []
        if entry.tier_label:
            parts.append(entry.tier_label)
        if entry.complexity_score is not None:
            parts.append(f"复杂度 {entry.complexity_score}")
        if entry.detail:
            parts.append(entry.detail)
        return " | ".join(parts) if parts else "常规"

    def refresh_queue(self) -> None:
        all_entries, paused = self._snapshot_provider()
        self._is_paused = bool(paused)

        running_cnt = sum(1 for e in all_entries if e.state == "running")
        waiting_cnt = sum(1 for e in all_entries if e.state == "queued")
        state_text = "已暂停" if self._is_paused else "运行中"
        self.lbl_summary.setText(
            f"运行中: {running_cnt}  |  等待排队: {waiting_cnt}  |  状态: {state_text}"
        )
        new_btn_text = "继续队列" if self._is_paused else "暂停队列"
        if self.btn_pause_resume.text() != new_btn_text:
            self.btn_pause_resume.setText(new_btn_text)
            self._refresh_icons()

        prev_keys = {(e.kind, e.task_id) for e in self._selected_entries()}
        kind_filter = _FILTER_TO_KIND.get(self.cmb_stage.currentText())
        filtered = [e for e in all_entries if kind_filter is None or e.kind == kind_filter]
        self._visible_entries = filtered

        p = self._palette
        run_bg = QBrush(QColor(p.badge_run_bg))
        run_fg = QBrush(QColor(p.badge_run_fg))
        wait_bg = QBrush(QColor(p.badge_warn_bg if self._is_paused else p.chip_bg))
        wait_fg = QBrush(QColor(p.badge_warn_fg if self._is_paused else p.chip_fg))

        self.tbl.blockSignals(True)
        try:
            self.tbl.setRowCount(len(filtered))
            selected_rows: List[int] = []
            for r, entry in enumerate(filtered):
                idx_item = QTableWidgetItem(str(r + 1))
                idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                state_item = QTableWidgetItem("运行中" if entry.state == "running" else "排队中")
                state_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if entry.state == "running":
                    state_item.setBackground(run_bg)
                    state_item.setForeground(run_fg)
                else:
                    state_item.setBackground(wait_bg)
                    state_item.setForeground(wait_fg)

                stage_item = QTableWidgetItem(_STAGE_LABELS.get(entry.kind, entry.kind))
                stage_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                dno_item = QTableWidgetItem(entry.drawing_number)
                name_item = QTableWidgetItem(entry.part_name)
                grp_item = QTableWidgetItem(entry.source_group)
                detail_item = QTableWidgetItem(self._format_detail(entry))

                self.tbl.setItem(r, 0, idx_item)
                self.tbl.setItem(r, 1, state_item)
                self.tbl.setItem(r, 2, stage_item)
                self.tbl.setItem(r, 3, dno_item)
                self.tbl.setItem(r, 4, name_item)
                self.tbl.setItem(r, 5, grp_item)
                self.tbl.setItem(r, 6, detail_item)

                if (entry.kind, entry.task_id) in prev_keys:
                    selected_rows.append(r)

            sel_model = self.tbl.selectionModel()
            sel_model.clearSelection()
            model = self.tbl.model()
            flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
            for r in selected_rows:
                sel_model.select(model.index(r, 0), flags)
        finally:
            self.tbl.blockSignals(False)

        self._update_action_buttons()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh_queue()
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def hideEvent(self, event) -> None:
        self._refresh_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._refresh_timer.stop()
        super().closeEvent(event)
