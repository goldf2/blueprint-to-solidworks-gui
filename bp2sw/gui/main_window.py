"""Main PySide6 desktop GUI window for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import datetime
import json
import os
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtGui import QBrush, QColor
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
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..antigravity_agent import AntigravityBridgeManager, AntigravityCLIAgent
from ..cad_ingest import ALL_SUPPORTED_EXTS, FORMAT_PRIORITY, ingest_source_file
from ..config import AI_ENGINES, AppConfig
from ..excel_tracker import (
    export_progress_excel,
    guess_drawing_no_from_filename,
    load_bom_excel,
    normalize_drawing_no,
)
from ..physics_validator import ValidationResult, validate_blueprint_spec
from ..presets import get_demo_presets
from ..schemas import BlueprintSpec, QAReport, TaskRecord
from ..sw_engine import BuildOutput
from ..updater import UpdateInfo
from ..version import APP_VERSION
from ..workers import (
    GeminiAnalyzeRunnable,
    GeminiQARunnable,
    SolidWorksQueueWorker,
)
from .image_viewer import ImageViewerWidget
from .settings_dialog import SettingsDialog
from .update_dialog import UpdateCheckThread, UpdateDialog


IMG_EXTS = ALL_SUPPORTED_EXTS


class AntigravityBridgeDialog(QDialog):
    """Shows the auto-copied 1-line Antigravity command and live watcher hint."""

    def __init__(self, title: str, batch_path: Path, prompt_text: str, count: int, cfg: AppConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.prompt_text = prompt_text
        self.batch_path = batch_path
        self.setWindowTitle(title)
        self.resize(680, 340)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        banner = QLabel(
            f"<b>已导出 {count} 张蓝图到 Antigravity 并发桥接队列，并将下方指令自动复制到剪贴板！</b><br>"
            "请直接切到 <b>Antigravity 聊天窗口</b> 按 <b>Ctrl+V</b> 回车（复用你的 Antigravity 订阅额度）。<br>"
            "本桌面窗口已在后台每 1.5 秒实时监听结果目录，每完成一张即自动热更新！"
        )
        banner.setWordWrap(True)
        banner.setStyleSheet("background: #132236; color: #e0f2fe; padding: 10px; border-radius: 6px; border: 1px solid #2563eb;")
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
        btn_copy = QPushButton("📋 重新复制指令")
        btn_copy.setObjectName("primaryBtn")
        btn_copy.clicked.connect(self._copy_prompt)
        btn_open_dir = QPushButton("📂 打开桥接目录")
        btn_open_dir.clicked.connect(lambda: os.startfile(str(self.batch_path.parent)))
        btn_ok = QPushButton("知道了（后台持续监听）")
        btn_ok.setObjectName("successBtn")
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_copy)
        row.addWidget(btn_open_dir)
        row.addStretch()
        row.addWidget(btn_ok)
        v.addLayout(row)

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
        self._update_thread: Optional[UpdateCheckThread] = None
        self._latest_update_info: Optional[UpdateInfo] = None
        # Active background job tracker: key=(kind, tid) -> (stage_text, start_epoch)
        self._running_jobs: Dict[Tuple[str, str], Tuple[str, float]] = {}

        self.thread_pool = QThreadPool.globalInstance()
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))

        self.sw_worker = SolidWorksQueueWorker(self.cfg)
        self.sw_worker.sw_connection_changed.connect(self._on_sw_connection_changed)
        self.sw_worker.task_started.connect(self._on_sw_started)
        self.sw_worker.task_log.connect(self._on_sw_log)
        self.sw_worker.task_finished.connect(self._on_sw_finished)
        self.sw_worker.task_failed.connect(self._on_sw_failed)

        self.setWindowTitle(f"蓝图转 SolidWorks 智能工作台 v{APP_VERSION} (Antigravity / Gemini + SolidWorks 2025)")
        self.resize(1540, 920)
        self._build_ui()
        self._load_saved_state()
        self.sw_worker.start()

        # Live watcher polling `_antigravity_bridge/results` every 1.5s
        self.bridge_timer = QTimer(self)
        self.bridge_timer.setInterval(1500)
        self.bridge_timer.timeout.connect(self._poll_antigravity_bridge)
        self.bridge_timer.start()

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
    def _build_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        main_vbox = QVBoxLayout(central)
        main_vbox.setContentsMargins(8, 8, 8, 6)
        main_vbox.setSpacing(6)

        # ---- Top Action Bar ----
        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)

        btn_add_files = QPushButton("＋ 导入图纸/CAD")
        btn_add_files.setToolTip("支持导入 JPG/PNG/WMF/EMF/DWG(含样条曲线)/DXF/DWF/DWFx/PDF")
        btn_add_files.clicked.connect(self._import_files)
        btn_add_folder = QPushButton("📂 导入文件夹")
        btn_add_folder.clicked.connect(self._import_folder)
        btn_import_bom = QPushButton("📋 导入 BOM")
        btn_import_bom.clicked.connect(self._import_bom)
        btn_load_demo = QPushButton("★ 示例样板")
        btn_load_demo.setObjectName("accentBtn")
        btn_load_demo.clicked.connect(self._load_demo_presets)

        # Quick Engine Switcher right on the toolbar!
        self.cb_engine_bar = QComboBox()
        self.cb_engine_bar.setFixedHeight(34)
        self.cb_engine_bar.setMinimumWidth(220)
        self._engine_keys = list(AI_ENGINES.keys())
        for k in self._engine_keys:
            self.cb_engine_bar.addItem(AI_ENGINES[k], k)
        cur_idx = self._engine_keys.index(self.cfg.ai_engine) if self.cfg.ai_engine in self._engine_keys else 0
        self.cb_engine_bar.setCurrentIndex(cur_idx)
        self.cb_engine_bar.currentIndexChanged.connect(self._on_engine_switched)

        self.chk_auto_chain = QCheckBox("识图完自动SW出图")
        self.chk_auto_chain.setChecked(self.cfg.auto_build_sw_after_analyze)
        self.chk_auto_chain.setToolTip("勾选后，每完成一张蓝图识图即自动排入 SolidWorks 建模与出图")
        self.chk_auto_chain.toggled.connect(self._on_auto_chain_toggled)

        btn_analyze_batch = QPushButton("⚡ 并发识图")
        btn_analyze_batch.setObjectName("primaryBtn")
        btn_analyze_batch.clicked.connect(self._run_batch_analyze)

        btn_sw_batch = QPushButton("🔧 批量 SW 建模出图")
        btn_sw_batch.setObjectName("successBtn")
        btn_sw_batch.clicked.connect(self._run_batch_sw)

        btn_qa_batch = QPushButton("🔍 视觉 QA")
        btn_qa_batch.clicked.connect(self._run_batch_qa)

        btn_export_excel = QPushButton("📊 进度表")
        btn_export_excel.clicked.connect(self._export_excel)

        btn_stop = QPushButton("⏹ 停止")
        btn_stop.setObjectName("dangerBtn")
        btn_stop.clicked.connect(self._stop_queues)

        btn_settings = QPushButton("⚙ 设置")
        btn_settings.clicked.connect(self._open_settings)

        for b in (btn_add_files, btn_add_folder, btn_import_bom, btn_load_demo):
            b.setFixedHeight(34)
            top_bar.addWidget(b)
        top_bar.addWidget(self.cb_engine_bar)
        top_bar.addWidget(self.chk_auto_chain)
        for b in (btn_analyze_batch, btn_sw_batch, btn_qa_batch, btn_export_excel, btn_stop, btn_settings):
            b.setFixedHeight(34)
            top_bar.addWidget(b)
        top_bar.addStretch()
        main_vbox.addLayout(top_bar)

        # ---- Main 3-Pane Horizontal Splitter + Bottom Log Vertical Splitter ----
        v_split = QSplitter(Qt.Orientation.Vertical)
        h_split = QSplitter(Qt.Orientation.Horizontal)

        # === LEFT PANE: Task Queue Table ===
        left_panel = QWidget()
        left_vbox = QVBoxLayout(left_panel)
        left_vbox.setContentsMargins(0, 0, 0, 0)
        left_vbox.setSpacing(6)

        filter_row = QHBoxLayout()
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索图号 / 名称...")
        self.ed_search.textChanged.connect(self._apply_table_filter)
        btn_sel_all = QPushButton("全选")
        btn_sel_none = QPushButton("取消")
        btn_sel_todo = QPushButton("仅选待办")
        btn_clear_list = QPushButton("清空")
        for b in (btn_sel_all, btn_sel_none, btn_sel_todo, btn_clear_list):
            b.setFixedHeight(28)
        btn_sel_all.clicked.connect(lambda: self._batch_check("all"))
        btn_sel_none.clicked.connect(lambda: self._batch_check("none"))
        btn_sel_todo.clicked.connect(lambda: self._batch_check("todo"))
        btn_clear_list.clicked.connect(self._clear_tasks)

        filter_row.addWidget(self.ed_search, stretch=1)
        filter_row.addWidget(btn_sel_all)
        filter_row.addWidget(btn_sel_none)
        filter_row.addWidget(btn_sel_todo)
        filter_row.addWidget(btn_clear_list)
        left_vbox.addLayout(filter_row)

        self.tbl = QTableWidget(0, 7)
        self.tbl.setHorizontalHeaderLabels(["选", "图号", "名称", "识图", "SW建模", "QA", "重量偏差"])
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.verticalHeader().setVisible(False)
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
        left_vbox.addWidget(self.tbl, stretch=1)
        h_split.addWidget(left_panel)

        # === CENTER PANE: Multi-Tab Visual Preview ===
        self.center_tabs = QTabWidget()

        self.viewer_orig = ImageViewerWidget(allow_rotate=True, empty_hint="请从左侧选择或导入一张扫描蓝图")
        self.viewer_orig.rotation_changed.connect(self._on_manual_rotation)
        self.center_tabs.addTab(self.viewer_orig, "📐 原始蓝图")

        tab_3d = QWidget()
        v3d = QVBoxLayout(tab_3d)
        v3d.setContentsMargins(4, 4, 4, 4)
        bar3d = QHBoxLayout()
        btn_open_part = QPushButton("在 SolidWorks 中打开 .SLDPRT")
        btn_open_part.clicked.connect(lambda: self._open_current_sw_file("part"))
        btn_open_out = QPushButton("打开输出文件夹")
        btn_open_out.clicked.connect(self._open_output_folder)
        bar3d.addWidget(btn_open_part)
        bar3d.addWidget(btn_open_out)
        bar3d.addStretch()
        v3d.addLayout(bar3d)
        self.viewer_3d = ImageViewerWidget(allow_rotate=False, empty_hint="尚未生成 3D 预览")
        v3d.addWidget(self.viewer_3d, stretch=1)
        self.center_tabs.addTab(tab_3d, "🧊 3D 模型预览")

        tab_drw = QWidget()
        vdrw = QVBoxLayout(tab_drw)
        vdrw.setContentsMargins(4, 4, 4, 4)
        bardrw = QHBoxLayout()
        btn_open_drw = QPushButton("在 SolidWorks 中打开 .SLDDRW")
        btn_open_drw.clicked.connect(lambda: self._open_current_sw_file("drw"))
        btn_open_pdf = QPushButton("打开 PDF 工程图")
        btn_open_pdf.clicked.connect(self._open_current_pdf)
        bardrw.addWidget(btn_open_drw)
        bardrw.addWidget(btn_open_pdf)
        bardrw.addStretch()
        vdrw.addLayout(bardrw)
        self.viewer_drw = ImageViewerWidget(allow_rotate=False, empty_hint="尚未生成工程图预览")
        vdrw.addWidget(self.viewer_drw, stretch=1)
        self.center_tabs.addTab(tab_drw, "📄 国标工程图预览")

        tab_cmp = QWidget()
        vcmp = QVBoxLayout(tab_cmp)
        vcmp.setContentsMargins(4, 4, 4, 4)
        cmp_split = QSplitter(Qt.Orientation.Horizontal)
        self.viewer_cmp_left = ImageViewerWidget(allow_rotate=False, empty_hint="原蓝图")
        self.viewer_cmp_right = ImageViewerWidget(allow_rotate=False, empty_hint="SolidWorks 生成工程图")
        cmp_split.addWidget(self.viewer_cmp_left)
        cmp_split.addWidget(self.viewer_cmp_right)
        vcmp.addWidget(cmp_split, stretch=3)
        self.txt_qa_report = QPlainTextEdit()
        self.txt_qa_report.setReadOnly(True)
        self.txt_qa_report.setMaximumHeight(130)
        self.txt_qa_report.setPlaceholderText("视觉 QA 比对结果将显示在这里...")
        vcmp.addWidget(self.txt_qa_report, stretch=1)
        self.center_tabs.addTab(tab_cmp, "⚖ 原图 vs 工程图对照 / QA")

        h_split.addWidget(self.center_tabs)

        # === RIGHT PANE: Structured Spec Inspector & Single-Item Actions ===
        right_panel = QWidget()
        right_vbox = QVBoxLayout(right_panel)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(6)

        grp_info = QGroupBox("当前零件摘要与物理校验")
        grp_info.setMinimumHeight(112)
        info_v = QVBoxLayout(grp_info)
        self.lbl_summary = QLabel("未选择任务")
        self.lbl_summary.setWordWrap(True)
        self.lbl_summary.setStyleSheet("color: #e2e8f0; font-size: 12px;")
        info_v.addWidget(self.lbl_summary)
        right_vbox.addWidget(grp_info)

        single_bar = QHBoxLayout()
        btn_one_ai = QPushButton("单张识图")
        btn_one_ai.setObjectName("primaryBtn")
        btn_one_ai.clicked.connect(self._run_single_analyze)
        btn_one_sw = QPushButton("单张 SW 建模出图")
        btn_one_sw.setObjectName("successBtn")
        btn_one_sw.clicked.connect(self._run_single_sw)
        btn_one_qa = QPushButton("单张 QA")
        btn_one_qa.clicked.connect(self._run_single_qa)
        for b in (btn_one_ai, btn_one_sw, btn_one_qa):
            b.setFixedHeight(32)
            single_bar.addWidget(b)
        right_vbox.addLayout(single_bar)

        self.spec_tabs = QTabWidget()

        tab_json = QWidget()
        vj = QVBoxLayout(tab_json)
        vj.setContentsMargins(4, 4, 4, 4)
        self.ed_spec_json = QPlainTextEdit()
        self.ed_spec_json.setObjectName("codeEditor")
        self.ed_spec_json.setPlaceholderText("识图生成的结构化 JSON 参数将显示在这里，可直接编辑后点击【应用并校验】...")
        vj.addWidget(self.ed_spec_json, stretch=1)
        btn_apply_json = QPushButton("✓ 应用编辑的 JSON 并做重量预校验")
        btn_apply_json.clicked.connect(self._apply_edited_spec)
        vj.addWidget(btn_apply_json)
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

        h_split.setSizes([475, 635, 420])
        v_split.addWidget(h_split)

        # === BOTTOM PANE: Live Log + Progress ===
        log_panel = QWidget()
        log_v = QVBoxLayout(log_panel)
        log_v.setContentsMargins(0, 0, 0, 0)
        log_v.setSpacing(4)
        prog_row = QHBoxLayout()
        prog_row.addWidget(QLabel("实时执行日志"))
        self.lbl_activity = QLabel("空闲就绪")
        self.lbl_activity.setStyleSheet("color: #38bdf8; font-weight: 600; padding: 0 8px;")
        prog_row.addWidget(self.lbl_activity)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(260)
        prog_row.addWidget(self.progress_bar)
        prog_row.addStretch(1)
        btn_clear_log = QPushButton("清空日志")
        btn_clear_log.setFixedHeight(24)
        btn_clear_log.clicked.connect(lambda: self.log_box.clear())
        prog_row.addWidget(btn_clear_log)
        log_v.addLayout(prog_row)

        self.log_box = QPlainTextEdit()
        self.log_box.setObjectName("logBox")
        self.log_box.setReadOnly(True)
        log_v.addWidget(self.log_box, stretch=1)

        v_split.addWidget(log_panel)
        v_split.setSizes([720, 160])
        main_vbox.addWidget(v_split, stretch=1)

        # ---- Status Bar ----
        sb = QStatusBar(self)
        self.setStatusBar(sb)
        self.lbl_sw_status = QLabel("SolidWorks: 正在连接...")
        self.btn_reconnect_sw = QPushButton("重连 SW")
        self.btn_reconnect_sw.setFixedHeight(24)
        self.btn_reconnect_sw.setStyleSheet("padding: 2px 10px; font-size: 12px;")
        self.btn_reconnect_sw.clicked.connect(self.sw_worker.enqueue_check_connection)
        self.lbl_bridge_status = QLabel("● Antigravity 实时监听就绪")
        self.lbl_bridge_status.setStyleSheet("color: #38bdf8; margin-left: 10px;")
        self.btn_output_cfg = QPushButton("")
        self.btn_output_cfg.setFixedHeight(24)
        self.btn_output_cfg.setStyleSheet("padding: 2px 10px; font-size: 12px;")
        self.btn_output_cfg.setToolTip("点击快速配置保存文件夹与生成类型（SLDPRT / STEP / SLDDRW / PDF / DWG）")
        self.btn_output_cfg.clicked.connect(lambda: self._open_settings(tab_index=2))
        self.lbl_model_status = QLabel("")
        self.lbl_stats = QLabel("进度: 0 / 0")
        self.btn_version = QPushButton(f"v{APP_VERSION} · 检查更新")
        self.btn_version.setFixedHeight(24)
        self.btn_version.setStyleSheet("padding: 2px 10px; font-size: 12px;")
        self.btn_version.setToolTip("检查 GitHub Releases 最新版本并支持一键自动更新")
        self.btn_version.clicked.connect(lambda: self._check_for_updates(silent=False))
        self._refresh_engine_label()

        sb.addWidget(self.lbl_sw_status)
        sb.addWidget(self.btn_reconnect_sw)
        sb.addWidget(self.lbl_bridge_status)
        sb.addWidget(self.btn_output_cfg)
        sb.addPermanentWidget(self.lbl_model_status)
        sb.addPermanentWidget(self.lbl_stats)
        sb.addPermanentWidget(self.btn_version)

    def _refresh_engine_label(self):
        if self.cfg.ai_engine == "antigravity_bridge":
            self.lbl_model_status.setText(f"引擎: Antigravity 订阅协作 (建议并发 {self.cfg.max_gemini_workers})")
        elif self.cfg.ai_engine == "antigravity_cli":
            m = self.cfg.agy_model or "默认订阅模型"
            self.lbl_model_status.setText(f"引擎: Antigravity CLI ({m}, 并发 {self.cfg.max_gemini_workers})")
        else:
            self.lbl_model_status.setText(f"引擎: Gemini API ({self.cfg.gemini_model}, 并发 {self.cfg.max_gemini_workers})")
        out_name = Path(self.cfg.output_dir).name or self.cfg.output_dir
        self.btn_output_cfg.setText(f"📁 导出: {self.cfg.export_summary_text()} → {out_name}")
        self.btn_output_cfg.setToolTip(
            f"主输出路径：{self.cfg.output_dir}\n"
            f"3D 零件路径：{self.cfg.resolve_parts_dir()}\n"
            f"工程图路径：{self.cfg.resolve_drawings_dir()}\n"
            f"点击修改保存位置与导出文件类型"
        )

    def _on_engine_switched(self, idx: int):
        eng = self.cb_engine_bar.itemData(idx)
        if eng:
            self.cfg.ai_engine = eng
            self.cfg.save()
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

    def _tick_running_progress(self):
        if not self._running_jobs:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            total = len(self.tasks)
            sw_done = sum(1 for t in self.tasks if "完成" in t.sw_status)
            pct = int(sw_done / total * 100) if total else 0
            self.lbl_activity.setText(f"就绪 · SW 完成 {sw_done}/{total}")
            self.lbl_activity.setStyleSheet("color: #94a3b8; font-weight: 500; padding: 0 8px;")
            self.progress_bar.setFormat("%p%")
            self.progress_bar.setValue(pct)
            return

        # Show live animated progress bar + bright ticking stage label right beside it!
        if self.progress_bar.maximum() != 0:
            self.progress_bar.setRange(0, 0)
        now = time.time()
        items = list(self._running_jobs.items())
        (k0, tid0), (stage0, t_start0) = items[0]
        dno0 = self.task_map[tid0].drawing_number if tid0 in self.task_map else tid0
        el0 = max(0, int(now - t_start0))
        extra = f" 等 {len(items)} 项并发中" if len(items) > 1 else ""
        self.lbl_activity.setText(f"⏳ {dno0}{extra} · {stage0} (已耗时 {el0}s)")
        self.lbl_activity.setStyleSheet("color: #38bdf8; font-weight: 700; padding: 0 8px;")

        # Update table status cell text live with compact elapsed seconds
        for (kind, tid), (stage, t_start) in items:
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
        try:
            payload = [t.model_dump() for t in self.tasks]
            self._state_file().write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _load_saved_state(self):
        sf = self._state_file()
        if sf.exists():
            try:
                raw = json.loads(sf.read_text(encoding="utf-8"))
                for item in raw:
                    t = TaskRecord.model_validate(item)
                    self.tasks.append(t)
                    self.task_map[t.task_id] = t
                self._rebuild_table()
                self.log(f"已恢复上次项目进度：{len(self.tasks)} 张图纸。")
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
                t.sw_status = "排队中"
                self._refresh_task_row(t.task_id)
                self.sw_worker.enqueue_build(t)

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
    def _add_image_paths(self, paths: List[str]):
        existing_sources = {
            os.path.normcase(os.path.abspath(t.source_path or t.image_path))
            for t in self.tasks
            if (t.source_path or t.image_path)
        }
        added = 0
        failed = 0
        for p in paths:
            ap = os.path.abspath(p)
            if os.path.normcase(ap) in existing_sources:
                continue
            ext = Path(ap).suffix.lower()
            try:
                if ext not in (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"):
                    self.log(f"[导入解析] 正在转换 {Path(ap).name} ({ext.upper()}) ...")
                    QApplication.processEvents()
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
                dxf_path=ing.dxf_path,
                vector_summary=ing.vector_summary,
                notes=note_init,
            )
            self.tasks.append(task)
            self.task_map[task.task_id] = task
            existing_sources.add(os.path.normcase(ap))
            added += 1
            if ing.source_kind != "image":
                spl_tag = f"（含 {ing.spline_count} 条样条曲线 SPLINE）" if ing.has_splines else ""
                self.log(f"[导入完成] {Path(ap).name} [{ing.source_kind.upper()}]{spl_tag}")

        if added:
            self._rebuild_table()
            self._save_state()
            self.log(f"已导入 {added} 份图纸/CAD文件（失败 {failed}，当前共 {len(self.tasks)} 项）。")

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

    def _import_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择蓝图/CAD文件夹", self.cfg.last_import_dir)
        if not folder:
            return
        self.cfg.last_import_dir = folder
        self.cfg.save()

        # Deduplicate same-stem files in the same subfolder by format priority (e.g. prefer DWG/JPG over duplicate PDF)
        best_by_key: Dict[Tuple[str, str], Tuple[int, str]] = {}
        auto_bom = None
        def _is_bom_xlsx(filename: str) -> bool:
            up = filename.upper()
            if not up.endswith(".XLSX") or up.startswith("~$") or "进度表" in filename:
                return False
            return any(k in up for k in ("BOM", "清单", "明细", "零件表"))

        fallback_xlsx = None
        for root, _, filenames in os.walk(folder):
            for fn in sorted(filenames):
                ext = Path(fn).suffix.lower()
                full = os.path.join(root, fn)
                if ext == ".xlsx" and not fn.startswith("~$") and "进度表" not in fn:
                    if _is_bom_xlsx(fn) and auto_bom is None:
                        auto_bom = full
                    elif fallback_xlsx is None:
                        fallback_xlsx = full
                if ext in IMG_EXTS:
                    if "gigapixel" in fn.lower() or fn.lower().startswith("thumbs"):
                        continue
                    stem_key = (os.path.normcase(root), Path(fn).stem.lower())
                    prio = FORMAT_PRIORITY.get(ext, 99)
                    if stem_key not in best_by_key or prio < best_by_key[stem_key][0]:
                        best_by_key[stem_key] = (prio, full)
        found = [v[1] for v in best_by_key.values()]

        if auto_bom is None:
            # Also check parent folder & sibling A4 folder for a BOM workbook
            pdir = Path(folder).parent
            for probe_dir in (pdir, pdir / "A4"):
                if probe_dir.is_dir():
                    for cand in sorted(probe_dir.glob("*.xlsx")):
                        if _is_bom_xlsx(cand.name):
                            auto_bom = str(cand)
                            break
                        elif not cand.name.startswith("~$") and "进度表" not in cand.name and fallback_xlsx is None:
                            fallback_xlsx = str(cand)
                if auto_bom:
                    break
        if auto_bom is None:
            auto_bom = fallback_xlsx

        if auto_bom and not self.bom_data:
            try:
                self.bom_data = load_bom_excel(auto_bom)
                self.log(f"已自动识别并加载 BOM 表: {os.path.basename(auto_bom)} ({len(self.bom_data)} 项)")
            except Exception as e:
                self.log(f"自动解析 BOM 失败: {e}")

        self._add_image_paths(found)
        # Also enrich any already-loaded tasks with newly found BOM info!
        if self.bom_data:
            enriched = 0
            for t in self.tasks:
                norm = normalize_drawing_no(t.drawing_number or guess_drawing_no_from_filename(t.image_path))
                if norm in self.bom_data:
                    b = self.bom_data[norm]
                    if not t.part_name and b["part_name"]:
                        t.part_name = b["part_name"]
                        enriched += 1
                    if not t.material and b["material"]:
                        t.material = b["material"]
                    if not t.bom_qty and b["qty"]:
                        t.bom_qty = b["qty"]
                    if t.bom_weight_kg is None and b["weight_kg"] is not None:
                        t.bom_weight_kg = b["weight_kg"]
            if enriched:
                self._rebuild_table()
                self._save_state()

    def _import_bom(self):
        xlsx, _ = QFileDialog.getOpenFileName(
            self, "选择 BOM 清单 Excel", self.cfg.last_import_dir, "Excel Files (*.xlsx)"
        )
        if not xlsx:
            return
        try:
            self.bom_data = load_bom_excel(xlsx)
            matched = 0
            for t in self.tasks:
                norm = normalize_drawing_no(t.drawing_number or guess_drawing_no_from_filename(t.image_path))
                if norm in self.bom_data:
                    b = self.bom_data[norm]
                    t.drawing_number = b["drawing_number"] or t.drawing_number
                    if b["part_name"]:
                        t.part_name = b["part_name"]
                    if b["material"]:
                        t.material = b["material"]
                    if b["qty"]:
                        t.bom_qty = b["qty"]
                    if b["weight_kg"] is not None:
                        t.bom_weight_kg = b["weight_kg"]
                    matched += 1
            self._rebuild_table()
            self._save_state()
            self.log(f"BOM 导入成功：{len(self.bom_data)} 条记录，已匹配当前列表 {matched} 项。")
        except Exception as e:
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
        self.log(f"已加载 3 个离线示例样板预设（新增 {added} 项），可直接点击【批量 SW 建模出图】测试！")

    # ------------------------------------------------------------------
    # Table Management & Selection
    # ------------------------------------------------------------------
    def _rebuild_table(self):
        prev_tid = self.current_task_id
        self.tbl.blockSignals(True)
        self.tbl.setRowCount(len(self.tasks))
        for row, t in enumerate(self.tasks):
            self._populate_row(row, t, keep_checked=True)
        self.tbl.blockSignals(False)
        self._apply_table_filter()
        self._update_stats()
        if prev_tid:
            for r, t in enumerate(self.tasks):
                if t.task_id == prev_tid:
                    self.tbl.selectRow(r)
                    break

    def _color_for_status(self, text: str) -> Optional[QColor]:
        if any(k in text for k in ("完成", "通过", "已核对")):
            return QColor("#14532d")
        if any(k in text for k in ("失败", "错误", "未通过")):
            return QColor("#7f1d1d")
        if any(k in text for k in ("中", "排队", "执行", "等待AGY")):
            return QColor("#1e3a8a")
        if any(k in text for k in ("警告", "待复核", "存疑")):
            return QColor("#713f12")
        return None

    def _populate_row(self, row: int, t: TaskRecord, keep_checked: bool = False):
        old_chk = self.tbl.item(row, 0)
        chk_state = old_chk.checkState() if (keep_checked and old_chk is not None) else Qt.CheckState.Checked
        chk = QTableWidgetItem()
        chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        chk.setCheckState(chk_state)
        chk.setData(Qt.ItemDataRole.UserRole, t.task_id)
        self.tbl.setItem(row, 0, chk)

        diff_str = f"{t.mass_diff_pct:+.1f}%" if t.mass_diff_pct is not None else "-"
        vals = [t.drawing_number, t.part_name or (Path(t.image_path).stem if t.image_path else "-"), t.analyze_status, t.sw_status, t.qa_status, diff_str]
        for c_off, val in enumerate(vals, start=1):
            it = QTableWidgetItem(str(val))
            if c_off in (3, 4, 5):
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                bg = self._color_for_status(str(val))
                if bg:
                    it.setBackground(QBrush(bg))
            elif c_off == 6:
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if t.mass_diff_pct is not None and abs(t.mass_diff_pct) > 25:
                    it.setBackground(QBrush(QColor("#713f12")))
            self.tbl.setItem(row, c_off, it)

    def _refresh_task_row(self, tid: str):
        for r, t in enumerate(self.tasks):
            if t.task_id == tid:
                self._populate_row(r, t, keep_checked=True)
                break
        if self.current_task_id == tid:
            self._show_task_details(self.task_map[tid])
        self._update_stats()
        self._save_state()

    def _apply_table_filter(self):
        q = self.ed_search.text().strip().lower()
        for r, t in enumerate(self.tasks):
            hay = f"{t.drawing_number} {t.part_name} {t.material} {t.image_path}".lower()
            self.tbl.setRowHidden(r, bool(q) and (q not in hay))

    def _batch_check(self, mode: str):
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

    def _get_checked_tasks(self) -> List[TaskRecord]:
        res = []
        for r, t in enumerate(self.tasks):
            if self.tbl.isRowHidden(r):
                continue
            it = self.tbl.item(r, 0)
            if it and it.checkState() == Qt.CheckState.Checked:
                res.append(t)
        return res

    def _clear_tasks(self):
        if not self.tasks:
            return
        ans = QMessageBox.question(self, "确认清空", "确定清空当前任务列表？（不会删除已生成的 SolidWorks 文件）")
        if ans == QMessageBox.StandardButton.Yes:
            self.tasks.clear()
            self.task_map.clear()
            self.current_task_id = None
            self._rebuild_table()
            self._save_state()

    def _on_row_selected(self):
        rows = self.tbl.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if 0 <= row < len(self.tasks):
            t = self.tasks[row]
            self.current_task_id = t.task_id
            self._show_task_details(t)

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
        self.lbl_summary.setText(
            f"<b>图号：</b>{t.drawing_number or '-'} &nbsp;|&nbsp; <b>名称：</b>{t.part_name or '-'} &nbsp;|&nbsp; <b>材料：</b>{t.material or '-'}<br>"
            f"<b>源文件：</b>{src_tag} &nbsp;|&nbsp; <b>建模类别：</b>{cat_txt} &nbsp;|&nbsp; <b>识图置信度：</b>{conf_txt}<br>"
            f"<b>重量核对：</b>蓝图 {wt_bp} vs 3D计算 {wt_3d} {diff}<br>"
            f"<b>备注：</b>{t.notes or '无'}"
        )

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
        self.lbl_stats.setText(f"总计 {total} | 识图 {ai_done} | SW建模 {sw_done} | QA通过 {qa_pass}")
        if not self._running_jobs:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            self.progress_bar.setFormat(f"SW 总体完成进度: {sw_done}/{total} (%p%)")
            self.progress_bar.setValue(int(sw_done / total * 100) if total else 0)

    # ------------------------------------------------------------------
    # Editing Spec JSON / Custom Script
    # ------------------------------------------------------------------
    def _apply_edited_spec(self):
        if not self.current_task_id:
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
        if not self.current_task_id:
            return
        t = self.task_map[self.current_task_id]
        t.custom_script = self.ed_custom_script.toPlainText()
        self._save_state()
        self.log(f"[{t.drawing_number}] 已保存自定义 SolidWorks 脚本修改。")

    # ------------------------------------------------------------------
    # Concurrent Blueprint Analysis & Visual QA (Antigravity Bridge / CLI / Gemini API)
    # ------------------------------------------------------------------
    def _check_engine_ready(self) -> bool:
        if self.cfg.ai_engine == "antigravity_bridge":
            return True
        if self.cfg.ai_engine == "antigravity_cli":
            ok, msg = AntigravityCLIAgent(self.cfg).is_available()
            if not ok:
                QMessageBox.warning(self, "未检测到 Antigravity CLI (agy)", msg)
            return ok
        # gemini_api
        if not self.cfg.resolve_api_key():
            ans = QMessageBox.question(
                self, "缺少 Gemini API Key",
                "当前引擎为【Gemini API Key】但尚未填写 Key。\n点击【Yes】打开设置（也可直接在顶部切换到【Antigravity 订阅并发协作】复用订阅额度）。",
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._open_settings()
            return bool(self.cfg.resolve_api_key())
        return True

    def _dispatch_analyze(self, task_list: List[TaskRecord]):
        valid = [t for t in task_list if t.image_path and os.path.exists(t.image_path)]
        if not valid:
            QMessageBox.information(self, "提示", "请先勾选包含有效扫描蓝图图片的任务。")
            return
        if not self._check_engine_ready():
            return

        # Mode 1: Antigravity Subscription File-Bridge (Parallel Subagents + Live Reload)
        if self.cfg.ai_engine == "antigravity_bridge":
            batch_path, prompt = AntigravityBridgeManager.export_pending_analyze_batch(
                valid, self.bom_data, self.cfg.output_dir, max_parallel=self.cfg.max_gemini_workers
            )
            for t in valid:
                t.analyze_status = "等待AGY并发..."
                self._refresh_task_row(t.task_id)
            QApplication.clipboard().setText(prompt)
            self.log(f"已导出 {len(valid)} 项待识图批次到 {batch_path}，并自动复制 Antigravity 并发指令到剪贴板！")
            dlg = AntigravityBridgeDialog(
                "Antigravity 订阅并发识图（实时监听已开启）", batch_path, prompt, len(valid), self.cfg, self
            )
            dlg.exec()
            return

        # Mode 2 & 3: Concurrent QThreadPool (Antigravity CLI `agy` OR Gemini API Key)
        AntigravityCLIAgent.reset_cancel()
        self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
        for t in valid:
            t.analyze_status = "排队中"
            self._refresh_task_row(t.task_id)
            bom_hint = self.bom_data.get(normalize_drawing_no(t.drawing_number))
            runnable = GeminiAnalyzeRunnable(self.cfg, t.model_copy(deep=True), bom_hint=bom_hint)
            runnable.signals.started.connect(self._on_ai_started)
            runnable.signals.progress.connect(self._on_ai_progress)
            runnable.signals.spec_ready.connect(self._on_ai_spec_ready)
            runnable.signals.finished.connect(
                lambda tid, sj, rot, val, scr, _r=runnable: self._handle_ai_finished(_r, tid, sj, rot, val, scr)
            )
            runnable.signals.failed.connect(
                lambda tid, err, _r=runnable: self._handle_ai_failed(_r, tid, err)
            )
            self._active_runnables.append(runnable)
            self.thread_pool.start(runnable)
        self.log(f"已派发 {len(valid)} 项并发识图任务（引擎={AI_ENGINES.get(self.cfg.ai_engine)}，并发={self.cfg.max_gemini_workers}）。")

    def _run_batch_analyze(self):
        self._dispatch_analyze(self._get_checked_tasks())

    def _run_single_analyze(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_analyze([self.task_map[self.current_task_id]])

    def _handle_ai_finished(self, runnable, tid: str, spec_json: str, applied_rot: int, val: ValidationResult, custom_script: str):
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)
        self._clear_job_running("ai", tid)
        self._on_ai_finished(tid, spec_json, applied_rot, val, custom_script)

    def _handle_ai_failed(self, runnable, tid: str, err: str):
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)
        self._clear_job_running("ai", tid)
        self._on_ai_failed(tid, err)

    def _on_ai_started(self, tid: str):
        if tid in self.task_map:
            t = self.task_map[tid]
            t.analyze_status = "识图中..."
            self._refresh_task_row(tid)
            self._set_job_running("ai", tid, "AI读取蓝图尺寸中...", reset_start=True)
            self.log(f"[{t.drawing_number}] 开始识图（单张约 20–40s，异形件自动追加脚本生成）...")

    def _on_ai_progress(self, tid: str, stage: str):
        if tid in self.task_map:
            t = self.task_map[tid]
            self._set_job_running("ai", tid, stage, reset_start=False)
            self.log(f"[{t.drawing_number}] {stage}")

    def _on_ai_spec_ready(self, tid: str, spec_json: str, applied_rot: int, val: ValidationResult):
        """Immediately populate recognized dimensions when Step 1 finishes before custom_script Step 2."""
        t = self.task_map.get(tid)
        if not t:
            return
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
        t = self.task_map.get(tid)
        if not t:
            return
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
        all_warns = list(spec.warnings) + list(val.warnings)
        t.analyze_status = "完成" if not all_warns else "完成(待复核)"
        t.notes = "；".join(all_warns) if all_warns else f"识别成功({spec.category})"
        self._refresh_task_row(tid)
        self.log(f"[识图完成] {t.drawing_number} {t.part_name} | 类别={spec.category} | 理论重={val.estimated_mass_kg}kg")

        if self.cfg.auto_build_sw_after_analyze:
            t.sw_status = "排队中"
            self._refresh_task_row(tid)
            self.sw_worker.enqueue_build(t)

    def _on_ai_failed(self, tid: str, err: str):
        t = self.task_map.get(tid)
        if not t:
            return
        t.analyze_status = "失败"
        t.notes = err.splitlines()[0][:160]
        self._refresh_task_row(tid)
        self.log(f"[识图失败] {t.drawing_number}: {err}")

    # ---- Visual QA ----
    def _dispatch_qa(self, task_list: List[TaskRecord]):
        ready = [t for t in task_list if t.preview_drw_path and os.path.exists(t.preview_drw_path) and t.image_path and os.path.exists(t.image_path)]
        if not ready:
            QMessageBox.information(self, "提示", "请先完成 SolidWorks 出图后再执行视觉 QA。")
            return
        if not self._check_engine_ready():
            return

        if self.cfg.ai_engine == "antigravity_bridge":
            batch_path, prompt = AntigravityBridgeManager.export_pending_qa_batch(
                ready, self.cfg.output_dir, max_parallel=self.cfg.max_gemini_workers
            )
            for t in ready:
                t.qa_status = "等待AGY质检..."
                self._refresh_task_row(t.task_id)
            QApplication.clipboard().setText(prompt)
            self.log(f"已导出 {len(ready)} 项视觉 QA 到 {batch_path}，并自动复制指令到剪贴板！")
            dlg = AntigravityBridgeDialog(
                "Antigravity 订阅并发视觉 QA（实时监听已开启）", batch_path, prompt, len(ready), self.cfg, self
            )
            dlg.exec()
            return

        AntigravityCLIAgent.reset_cancel()
        for t in ready:
            t.qa_status = "质检中..."
            self._refresh_task_row(t.task_id)
            self._set_job_running("qa", t.task_id, "AI视觉对比质检中...", reset_start=True)
            runnable = GeminiQARunnable(self.cfg, t.model_copy(deep=True))
            runnable.signals.progress.connect(lambda tid, msg: self._set_job_running("qa", tid, msg))
            runnable.signals.finished.connect(lambda tid, rep, _r=runnable: self._handle_qa_finished(_r, tid, rep))
            runnable.signals.failed.connect(lambda tid, err, _r=runnable: self._handle_qa_failed(_r, tid, err))
            self._active_runnables.append(runnable)
            self.thread_pool.start(runnable)
        self.log(f"已派发 {len(ready)} 项并发视觉质检 QA 任务。")

    def _handle_qa_finished(self, runnable, tid: str, report: QAReport):
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)
        self._clear_job_running("qa", tid)
        self._on_qa_finished(tid, report)

    def _handle_qa_failed(self, runnable, tid: str, err: str):
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)
        self._clear_job_running("qa", tid)
        self._on_qa_failed(tid, err)

    def _run_batch_qa(self):
        self._dispatch_qa(self._get_checked_tasks())

    def _run_single_qa(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_qa([self.task_map[self.current_task_id]])

    def _on_qa_finished(self, tid: str, report: QAReport):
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
        t = self.task_map.get(tid)
        if not t:
            return
        t.qa_status = "QA失败"
        t.qa_summary = err
        self._refresh_task_row(tid)
        self.log(f"[视觉QA失败] {t.drawing_number}: {err}")

    # ------------------------------------------------------------------
    # SolidWorks Single-Queue Execution
    # ------------------------------------------------------------------
    def _dispatch_sw(self, task_list: List[TaskRecord]):
        ready = [t for t in task_list if t.get_spec() is not None]
        if not ready:
            QMessageBox.information(self, "提示", "选中项尚无结构化参数 JSON。请先执行【并发识图】或点击【★ 示例样板】。")
            return
        for t in ready:
            t.sw_status = "排队中"
            self._refresh_task_row(t.task_id)
            self.sw_worker.enqueue_build(t)
        self.log(f"已将 {len(ready)} 项零件加入 SolidWorks 单队列，开始依次自动建模与出图...")

    def _run_batch_sw(self):
        self._dispatch_sw(self._get_checked_tasks())

    def _run_single_sw(self):
        if self.current_task_id and self.current_task_id in self.task_map:
            self._dispatch_sw([self.task_map[self.current_task_id]])

    def _on_sw_connection_changed(self, ok: bool, msg: str):
        color = "#10b981" if ok else "#ef4444"
        self.lbl_sw_status.setText(f"<span style='color:{color}; font-weight:600;'>● {msg}</span>")
        self.log(msg)

    def _on_sw_started(self, tid: str):
        if tid in self.task_map:
            self.task_map[tid].sw_status = "建模中..."
            self._refresh_task_row(tid)
            self._set_job_running("sw", tid, "SW建模与出图中...", reset_start=True)

    def _on_sw_log(self, tid: str, msg: str):
        prefix = f"[{self.task_map[tid].drawing_number}] " if tid in self.task_map else ""
        self.log(prefix + msg)
        if tid and ("sw", tid) in self._running_jobs:
            self._set_job_running("sw", tid, msg[:18])

    def _on_sw_finished(self, tid: str, out: BuildOutput, final_script: str):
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
            if self._check_engine_ready():
                self._dispatch_qa([t])

    def _on_sw_failed(self, tid: str, err: str):
        self._clear_job_running("sw", tid)
        t = self.task_map.get(tid)
        if not t:
            return
        t.sw_status = "失败"
        t.notes = err[:180]
        self._refresh_task_row(tid)
        self.log(f"[SW失败] {t.drawing_number}: {err}")

    def _stop_queues(self):
        self.sw_worker.clear_pending_builds()
        self.thread_pool.clear()
        AntigravityCLIAgent.cancel_all_running()
        self._running_jobs.clear()
        for t in self.tasks:
            if any(k in t.analyze_status for k in ("排队", "识图中", "生成脚本", "等待AGY")):
                t.analyze_status = "待识图"
            if t.sw_status == "排队中":
                t.sw_status = "待建模"
            if "质检中" in t.qa_status:
                t.qa_status = "未质检"
        self._rebuild_table()
        self._tick_running_progress()
        self.log("已终止在途并发识图子进程并清空排队队列。")

    # ------------------------------------------------------------------
    # External File Actions, Excel Export & Settings
    # ------------------------------------------------------------------
    def _open_current_sw_file(self, kind: str):
        if not self.current_task_id:
            return
        t = self.task_map[self.current_task_id]
        path = t.part_path if kind == "part" else t.drawing_path
        if not path or not os.path.exists(path):
            QMessageBox.information(self, "提示", "尚未生成对应的 SolidWorks 文件。")
            return
        self.sw_worker.enqueue_open_file(path)
        self.log(f"正在 SolidWorks 中打开: {path}")

    def _open_current_pdf(self):
        if not self.current_task_id:
            return
        t = self.task_map[self.current_task_id]
        if not t.pdf_path or not os.path.exists(t.pdf_path):
            QMessageBox.information(self, "提示", "尚未生成 PDF 工程图。")
            return
        os.startfile(t.pdf_path)

    def _open_output_folder(self):
        Path(self.cfg.output_dir).mkdir(parents=True, exist_ok=True)
        os.startfile(self.cfg.output_dir)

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
            self.log(f"已导出进度表 Excel: {save_path}")
            ans = QMessageBox.question(self, "导出成功", f"进度表已保存至：\n{save_path}\n\n是否立即打开查看？")
            if ans == QMessageBox.StandardButton.Yes:
                os.startfile(save_path)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _open_settings(self, tab_index: int = 0):
        dlg = SettingsDialog(self.cfg, self)
        if 0 <= tab_index < dlg.tabs.count():
            dlg.tabs.setCurrentIndex(tab_index)
        if dlg.exec():
            self.thread_pool.setMaxThreadCount(max(1, self.cfg.max_gemini_workers))
            self.sw_worker.update_config(self.cfg)
            self.cb_engine_bar.blockSignals(True)
            idx = self._engine_keys.index(self.cfg.ai_engine) if self.cfg.ai_engine in self._engine_keys else 0
            self.cb_engine_bar.setCurrentIndex(idx)
            self.cb_engine_bar.blockSignals(False)
            self.chk_auto_chain.blockSignals(True)
            self.chk_auto_chain.setChecked(self.cfg.auto_build_sw_after_analyze)
            self.chk_auto_chain.blockSignals(False)
            self._refresh_engine_label()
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
        if has_upd and info is not None:
            self._latest_update_info = info
            self.btn_version.setText(f"🆕 更新 {info.tag_name}")
            self.btn_version.setStyleSheet(
                "padding: 2px 10px; font-size: 12px; background: #065f46; color: #ecfdf5; border: 1px solid #10b981; font-weight: 700;"
            )
            self.log(f"[自动更新] {msg}")
            self._open_update_dialog(info)
        else:
            self.btn_version.setText(f"v{APP_VERSION} · 检查更新")
            if not silent:
                self.log(f"[版本检查] {msg}")
                QMessageBox.information(self, "版本检查", msg)

    def _open_update_dialog(self, info: UpdateInfo):
        dlg = UpdateDialog(info, http_proxy=self.cfg.http_proxy, parent=self)
        dlg.restart_requested.connect(self._shutdown_for_update)
        dlg.exec()

    def _shutdown_for_update(self):
        self.log("正在退出以应用最新版本更新...")
        self.close()
        QApplication.quit()

    def closeEvent(self, event):
        self.bridge_timer.stop()
        self.activity_timer.stop()
        AntigravityCLIAgent.cancel_all_running()
        self._save_state()
        self.sw_worker.shutdown()
        super().closeEvent(event)
