"""Settings dialog for Antigravity Subscription / CLI, Gemini API, and SolidWorks paths."""

from __future__ import annotations

import dataclasses
import logging
import sys
from typing import Optional

import shiboken6
from PySide6.QtCore import QSize, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..antigravity_agent import AntigravityCLIAgent
from ..config import (
    AI_ENGINES,
    AVAILABLE_AGY_AGENTS,
    AVAILABLE_AGY_MODELS,
    AVAILABLE_AGY_QA_AGENTS,
    AVAILABLE_AGY_SCRIPT_AGENTS,
    AVAILABLE_CODEX_MODELS,
    AVAILABLE_GEMINI_MODELS,
    AVAILABLE_OPENAI_MODELS,
    AVAILABLE_RESOLUTIONS,
    AVAILABLE_THINKING_LEVELS,
    OUTPUT_LAYOUT_MODES,
    QA_ACCEPTANCE_MODES,
    SW_EXECUTION_MODES,
    SW_LAUNCH_POLICIES,
    SW_PREFERRED_VERSIONS,
    AppConfig,
    detect_solidworks_templates,
)
from ..model_router import (
    AUTO_MODEL_DISPLAY,
    AUTO_MODEL_SENTINEL,
    normalize_model_setting,
)
from ..openai_agent import CodexCLIAgent
from ..sw_remote import RemoteSWClient, validate_remote_url
from .icons import make_icon
from .styles import THEME_ORDER, THEMES, ThemePalette, get_theme_palette

logger = logging.getLogger(__name__)


def _wrap_scroll(page: QWidget) -> QScrollArea:
    """Wrap a settings tab page in a theme-safe, frameless QScrollArea."""
    page.setObjectName("settingsScrollPage")
    page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    scroll = QScrollArea()
    scroll.setObjectName("settingsScroll")
    scroll.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setWidget(page)
    page.setAutoFillBackground(False)
    vp = scroll.viewport()
    if vp is not None:
        vp.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        vp.setAutoFillBackground(False)
    return scroll


def _configure_form(form: QFormLayout, *, nested: bool = False) -> None:
    """Apply consistent non-clipping form layout rules."""
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    if nested:
        form.setContentsMargins(10, 10, 12, 10)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
    else:
        form.setContentsMargins(14, 14, 18, 14)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(9)


def _configure_wide_combo(cb: QComboBox) -> None:
    """Prevent long combo items from inflating minimum width and clipping buttons."""
    cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    cb.setMinimumContentsLength(18)
    cb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)


def _format_model_display(value: str) -> str:
    return AUTO_MODEL_DISPLAY if normalize_model_setting(value) == AUTO_MODEL_SENTINEL else value


def _populate_model_combo(cb: QComboBox, items: list[str], current_value: str) -> None:
    cb.addItems([_format_model_display(item) for item in items])
    cb.setCurrentText(_format_model_display(current_value))


_RETIRED_PROBE_THREADS: set[QThread] = set()


class _RemoteHealthProbeThread(QThread):
    """Background probe thread so checking remote SW health never blocks the GUI."""

    result_ready = Signal(bool, str)

    def __init__(self, cfg: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._cfg = dataclasses.replace(cfg)

    def run(self) -> None:
        ok, msg = RemoteSWClient(self._cfg).check_health(timeout=8.0)
        self.result_ready.emit(bool(ok), str(msg))


class SettingsDialog(QDialog):
    def __init__(self, cfg: AppConfig, parent=None, palette: Optional[ThemePalette] = None):
        super().__init__(parent)
        self.cfg = cfg
        self._palette = palette or get_theme_palette(cfg.theme)
        self._remote_probe_thread: Optional[_RemoteHealthProbeThread] = None
        self.finished.connect(self._detach_remote_probe)
        self.setWindowTitle("系统设置 - 智能体引擎、保存路径与生成类型")
        self.setMinimumSize(680, 540)
        target_w, target_h = 820, 740
        scr = self.screen() or QApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            if avail.width() > 0 and avail.height() > 0:
                if avail.width() < target_w + 24:
                    target_w = max(self.minimumWidth(), min(target_w, avail.width() - 24))
                if avail.height() < target_h + 48:
                    target_h = max(self.minimumHeight(), min(target_h, avail.height() - 48))
        self.resize(target_w, target_h)

        root = QVBoxLayout(self)
        tabs = QTabWidget(self)
        self.tabs = tabs
        root.addWidget(tabs)

        # ---- Tab 1: Antigravity Subscription & Concurrency ----
        tab_agy = QWidget()
        form_agy = QFormLayout(tab_agy)
        _configure_form(form_agy)

        self.cb_engine = QComboBox()
        _configure_wide_combo(self.cb_engine)
        self._engine_keys = list(AI_ENGINES.keys())
        for k in self._engine_keys:
            self.cb_engine.addItem(AI_ENGINES[k], k)
        idx = self._engine_keys.index(cfg.ai_engine) if cfg.ai_engine in self._engine_keys else 0
        self.cb_engine.setCurrentIndex(idx)
        form_agy.addRow("当前识图智能体引擎:", self.cb_engine)

        self.cb_theme = QComboBox()
        _configure_wide_combo(self.cb_theme)
        for tid in THEME_ORDER:
            self.cb_theme.addItem(THEMES[tid].label, tid)
        active_tid = get_theme_palette(cfg.theme).id
        self.cb_theme.setCurrentIndex(THEME_ORDER.index(active_tid))
        form_agy.addRow("界面主题:", self.cb_theme)

        self.sp_workers = QSpinBox()
        self.sp_workers.setRange(1, 12)
        self.sp_workers.setValue(cfg.max_gemini_workers)
        form_agy.addRow("并发识图子代理 / 线程数:", self.sp_workers)

        self.chk_auto_sw = QCheckBox("识图结果回传后自动排入 SolidWorks 建模与出图（全自动流式流水线）")
        self.chk_auto_sw.setChecked(cfg.auto_build_sw_after_analyze)
        form_agy.addRow(self.chk_auto_sw)

        self.chk_pregen_script = QCheckBox("识图阶段同时预生成异形件 SW 脚本（默认关闭：建模时按需生成，可省约 60% Token）")
        self.chk_pregen_script.setChecked(cfg.pregenerate_custom_script_on_analyze)
        form_agy.addRow(self.chk_pregen_script)

        self.chk_auto_qa = QCheckBox("SolidWorks 建模出图完成后自动触发视觉质检")
        self.chk_auto_qa.setChecked(cfg.auto_qa_after_sw)
        form_agy.addRow(self.chk_auto_qa)

        self.chk_auto_skip_non_part = QCheckBox("导入时按文件名快速预筛非零件图（装配图/总图/原理图/明细表）")
        self.chk_auto_skip_non_part.setChecked(cfg.auto_skip_non_part_by_filename)
        self.chk_auto_skip_non_part.setToolTip(
            "开启后，导入命名明确为总装图/装配图/原理图/明细表/BOM表/接线图等非零件图时自动标记跳过，\n"
            "不消耗 AI 识图与 SW 建模队列（随时可右键【恢复按零件处理】）。"
        )
        form_agy.addRow(self.chk_auto_skip_non_part)

        self.sp_spec_self_check = QSpinBox()
        self.sp_spec_self_check.setRange(0, 2)
        self.sp_spec_self_check.setValue(cfg.auto_spec_self_check_retries)
        self.sp_spec_self_check.setToolTip("识图完成后若检测到物理校验警告、低置信度或参数缺失，自动触发像素重读修正的次数（0=关闭，1-2=自动自检重读）")
        form_agy.addRow("识图物理自检重读次数:", self.sp_spec_self_check)

        self.sp_qa_repair_rounds = QSpinBox()
        self.sp_qa_repair_rounds.setRange(0, 3)
        self.sp_qa_repair_rounds.setValue(cfg.auto_qa_repair_rounds)
        self.sp_qa_repair_rounds.setToolTip("0=仅评分不返工，1-3=QA未达标自动回灌修正并重建")
        form_agy.addRow("视觉质检闭环最大纠错轮次:", self.sp_qa_repair_rounds)

        self.sp_qa_pass_threshold = QSpinBox()
        self.sp_qa_pass_threshold.setRange(50, 100)
        self.sp_qa_pass_threshold.setValue(cfg.qa_pass_score_threshold)
        self.sp_qa_pass_threshold.setToolTip("视觉质检得分低于该阈值（或未通过/存在严重缺陷）时触发自动返工修正")
        form_agy.addRow("视觉质检及格分数线:", self.sp_qa_pass_threshold)

        self.cb_qa_acceptance_mode = QComboBox()
        _configure_wide_combo(self.cb_qa_acceptance_mode)
        self._qa_mode_keys = list(QA_ACCEPTANCE_MODES.keys())
        for qm_key in self._qa_mode_keys:
            self.cb_qa_acceptance_mode.addItem(QA_ACCEPTANCE_MODES[qm_key], qm_key)
        qm_idx = (
            self._qa_mode_keys.index(cfg.qa_acceptance_mode)
            if cfg.qa_acceptance_mode in self._qa_mode_keys
            else 0
        )
        self.cb_qa_acceptance_mode.setCurrentIndex(qm_idx)
        self.cb_qa_acceptance_mode.setToolTip(
            "切换验收口径后，会按已保存的 3D / 综合评分立即重新计算任务状态（0 Token、可无损切回）。"
        )
        form_agy.addRow("视觉质检验收口径:", self.cb_qa_acceptance_mode)

        self.chk_escalate_stubborn = QCheckBox("顽固件返工自动单件升档至高级模型（仅升档该零件，不影响其他零件）")
        self.chk_escalate_stubborn.setChecked(cfg.auto_escalate_stubborn_rework)
        self.chk_escalate_stubborn.setToolTip(
            "当单个零件返工后仍未通过（累计返工失败 >= 1）或进入第 2 轮质检返工时，\n"
            "仅针对该顽固件临时升档至高配模型（如 gemini-4-neon-high / gpt-5.4）攻克，\n"
            "队列中其余及后续普通零件仍保持当前低成本模型，绝不修改全局配置。"
        )
        form_agy.addRow(self.chk_escalate_stubborn)

        self.chk_auto_upd = QCheckBox("启动时自动检查 GitHub Releases 新版本")
        self.chk_auto_upd.setChecked(cfg.auto_check_updates)
        form_agy.addRow(self.chk_auto_upd)

        self.chk_include_prerelease = QCheckBox("检查更新时包含预发布测试版 (RC / Beta)")
        self.chk_include_prerelease.setChecked(cfg.include_prerelease_updates)
        form_agy.addRow(self.chk_include_prerelease)

        agy_row = QHBoxLayout()
        self.ed_agy_path = QLineEdit(cfg.agy_cli_path)
        self.ed_agy_path.setPlaceholderText("默认 agy（安装 Antigravity CLI 后可用）")
        btn_test_agy = QPushButton("检测 agy")
        btn_test_agy.setFixedWidth(82)
        btn_test_agy.clicked.connect(self._test_agy_cli)
        agy_row.addWidget(self.ed_agy_path, stretch=1)
        agy_row.addWidget(btn_test_agy)
        form_agy.addRow("Antigravity CLI 路径:", agy_row)

        self.cb_agy_model = QComboBox()
        _configure_wide_combo(self.cb_agy_model)
        self.cb_agy_model.setEditable(True)
        _populate_model_combo(self.cb_agy_model, AVAILABLE_AGY_MODELS, cfg.agy_model)
        self.cb_agy_model.setToolTip(
            "选择 auto (自动挡) 时按图纸复杂度自动分级路由：\n"
            "轻量件 -> gemini-helium-medium；中等件 -> gemini-4-neon-medium；\n"
            "高复杂件 -> gemini-4-neon-high；并支持反馈/报错自动升档与超时自动放宽。\n"
            "留空时默认使用 gemini-helium-medium。"
        )
        form_agy.addRow("agy CLI 模型 (推荐 auto):", self.cb_agy_model)

        self.cb_agy_script_model = QComboBox()
        _configure_wide_combo(self.cb_agy_script_model)
        self.cb_agy_script_model.setEditable(True)
        _populate_model_combo(self.cb_agy_script_model, AVAILABLE_AGY_MODELS, cfg.agy_script_model)
        self.cb_agy_script_model.setToolTip(
            "异形件脚本模型分层路由：选择 auto (自动挡) 按规格标注量、视图数、孔/螺孔/铸件/钣金特征\n"
            "自动选择 gemini-helium-medium -> gemini-4-neon-medium -> gemini-4-neon-high，\n"
            "并在脚本执行报错或静默拉伸失败返工时自动升档且放宽超时；留空则继承上方主模型。"
        )
        form_agy.addRow("异形件脚本模型 (留空同主模型):", self.cb_agy_script_model)

        self.cb_agy_agent = QComboBox()
        _configure_wide_combo(self.cb_agy_agent)
        self.cb_agy_agent.setEditable(True)
        self.cb_agy_agent.addItems(AVAILABLE_AGY_AGENTS)
        self.cb_agy_agent.setCurrentText(cfg.agy_agent)
        self.cb_agy_agent.setToolTip("留空则使用默认智能体；若本机未安装对应插件会自动回退。")
        form_agy.addRow("agy 识图智能体:", self.cb_agy_agent)

        self.cb_agy_script_agent = QComboBox()
        _configure_wide_combo(self.cb_agy_script_agent)
        self.cb_agy_script_agent.setEditable(True)
        self.cb_agy_script_agent.addItems(AVAILABLE_AGY_SCRIPT_AGENTS)
        self.cb_agy_script_agent.setCurrentText(cfg.agy_script_agent)
        self.cb_agy_script_agent.setToolTip("用于异形件自定义 SW 脚本生成（推荐只读 sw-script-generator，避免终端权限中断）；留空则自动回退。")
        form_agy.addRow("agy 脚本智能体:", self.cb_agy_script_agent)

        self.cb_agy_qa_agent = QComboBox()
        _configure_wide_combo(self.cb_agy_qa_agent)
        self.cb_agy_qa_agent.setEditable(True)
        self.cb_agy_qa_agent.addItems(AVAILABLE_AGY_QA_AGENTS)
        self.cb_agy_qa_agent.setCurrentText(cfg.agy_qa_agent)
        self.cb_agy_qa_agent.setToolTip("留空则使用默认智能体；若本机未安装对应插件会自动回退。")
        form_agy.addRow("agy 质检智能体:", self.cb_agy_qa_agent)

        # ---- OpenAI / GPT Compatible API GroupBox ----
        self.grp_openai = QGroupBox("OpenAI / GPT 兼容 API 配置")
        form_oai = QFormLayout(self.grp_openai)
        _configure_form(form_oai, nested=True)

        oai_key_row = QHBoxLayout()
        self.ed_openai_api_key = QLineEdit(cfg.openai_api_key)
        self.ed_openai_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_openai_api_key.setPlaceholderText("OpenAI / 中转站 API Key（本地 Ollama/vLLM 可留空）")
        btn_toggle_oai_key = QPushButton("显示")
        btn_toggle_oai_key.setCheckable(True)
        btn_toggle_oai_key.toggled.connect(
            lambda checked: self.ed_openai_api_key.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        oai_key_row.addWidget(self.ed_openai_api_key, stretch=1)
        oai_key_row.addWidget(btn_toggle_oai_key)
        form_oai.addRow("OpenAI API Key:", oai_key_row)

        self.ed_openai_base_url = QLineEdit(cfg.openai_base_url)
        self.ed_openai_base_url.setPlaceholderText("https://api.openai.com/v1 或 http://localhost:11434/v1")
        form_oai.addRow("API Base URL:", self.ed_openai_base_url)

        self.cb_openai_model = QComboBox()
        _configure_wide_combo(self.cb_openai_model)
        self.cb_openai_model.setEditable(True)
        _populate_model_combo(self.cb_openai_model, AVAILABLE_OPENAI_MODELS, cfg.openai_model)
        form_oai.addRow("主识图模型:", self.cb_openai_model)

        self.cb_openai_script_model = QComboBox()
        _configure_wide_combo(self.cb_openai_script_model)
        self.cb_openai_script_model.setEditable(True)
        _populate_model_combo(self.cb_openai_script_model, [""] + AVAILABLE_OPENAI_MODELS, cfg.openai_script_model)
        self.cb_openai_script_model.setToolTip("留空则沿用上方主识图模型。")
        form_oai.addRow("异形件脚本模型 (留空同主模型):", self.cb_openai_script_model)

        self.cb_openai_qa_model = QComboBox()
        _configure_wide_combo(self.cb_openai_qa_model)
        self.cb_openai_qa_model.setEditable(True)
        self.cb_openai_qa_model.addItems([""] + [m for m in AVAILABLE_OPENAI_MODELS if m != AUTO_MODEL_SENTINEL])
        self.cb_openai_qa_model.setCurrentText(cfg.openai_qa_model)
        self.cb_openai_qa_model.setToolTip("留空则沿用上方主识图模型。")
        form_oai.addRow("视觉质检模型 (留空同主模型):", self.cb_openai_qa_model)
        form_agy.addRow(self.grp_openai)

        # ---- Codex CLI GroupBox ----
        self.grp_codex = QGroupBox("Codex CLI 配置 (ChatGPT 订阅)")
        form_cdx = QFormLayout(self.grp_codex)
        _configure_form(form_cdx, nested=True)

        cdx_row = QHBoxLayout()
        self.ed_codex_cli_path = QLineEdit(cfg.codex_cli_path)
        self.ed_codex_cli_path.setPlaceholderText("默认 codex（自动搜索 PATH 与 %APPDATA%\\npm\\codex.cmd）")
        btn_browse_cdx = QPushButton("浏览...")
        btn_browse_cdx.setFixedWidth(72)
        btn_browse_cdx.clicked.connect(
            lambda: self._pick_file(self.ed_codex_cli_path, "Codex CLI (*.exe *.cmd *.bat);;All Files (*)")
        )
        btn_test_cdx = QPushButton("检测 codex")
        btn_test_cdx.setFixedWidth(92)
        btn_test_cdx.clicked.connect(self._test_codex_cli)
        cdx_row.addWidget(self.ed_codex_cli_path, stretch=1)
        cdx_row.addWidget(btn_browse_cdx)
        cdx_row.addWidget(btn_test_cdx)
        form_cdx.addRow("Codex CLI 路径:", cdx_row)

        self.cb_codex_model = QComboBox()
        _configure_wide_combo(self.cb_codex_model)
        self.cb_codex_model.setEditable(True)
        _populate_model_combo(self.cb_codex_model, AVAILABLE_CODEX_MODELS, cfg.codex_model)
        self.cb_codex_model.setToolTip("选择 auto 按复杂度分级路由；留空则使用 Codex CLI 默认账号模型。")
        form_cdx.addRow("Codex 主识图模型 (留空默认):", self.cb_codex_model)

        self.cb_codex_script_model = QComboBox()
        _configure_wide_combo(self.cb_codex_script_model)
        self.cb_codex_script_model.setEditable(True)
        _populate_model_combo(self.cb_codex_script_model, AVAILABLE_CODEX_MODELS, cfg.codex_script_model)
        self.cb_codex_script_model.setToolTip("选择 auto 按复杂度分级路由；留空则沿用上方 Codex 主识图模型。")
        form_cdx.addRow("Codex 脚本模型 (留空同主模型):", self.cb_codex_script_model)

        self.cb_codex_qa_model = QComboBox()
        _configure_wide_combo(self.cb_codex_qa_model)
        self.cb_codex_qa_model.setEditable(True)
        self.cb_codex_qa_model.addItems([m for m in AVAILABLE_CODEX_MODELS if m != AUTO_MODEL_SENTINEL])
        self.cb_codex_qa_model.setCurrentText(cfg.codex_qa_model)
        self.cb_codex_qa_model.setToolTip("留空则沿用上方 Codex 主识图模型。")
        form_cdx.addRow("Codex 质检模型 (留空同主模型):", self.cb_codex_qa_model)
        form_agy.addRow(self.grp_codex)

        tip_agy = QLabel(
            "使用【Antigravity 自动并发】或【Codex CLI 自动并发】可复用订阅账号免填 API Key；\n"
            "选择【OpenAI / GPT 兼容 API】支持官方、中转站及本地 Ollama/vLLM 端点。"
        )
        tip_agy.setObjectName("tipBanner")
        tip_agy.setWordWrap(True)
        tip_agy.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        form_agy.addRow(tip_agy)

        tabs.addTab(_wrap_scroll(tab_agy), "AI 智能体与引擎")

        self.cb_engine.currentIndexChanged.connect(self._sync_engine_groups)
        self._sync_engine_groups()

        # ---- Tab 2: Gemini API Key (Optional Standalone) ----
        tab_ai = QWidget()
        form_ai = QFormLayout(tab_ai)
        _configure_form(form_ai)

        key_row = QHBoxLayout()
        self.ed_api_key = QLineEdit(cfg.gemini_api_key)
        self.ed_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_api_key.setPlaceholderText("Google AI Studio API Key（仅切换为 Gemini API 模式时需要）")
        btn_toggle_key = QPushButton("显示")
        btn_toggle_key.setCheckable(True)
        btn_toggle_key.toggled.connect(
            lambda checked: self.ed_api_key.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        key_row.addWidget(self.ed_api_key, stretch=1)
        key_row.addWidget(btn_toggle_key)
        form_ai.addRow("Gemini API Key:", key_row)

        self.cb_model = QComboBox()
        _configure_wide_combo(self.cb_model)
        self.cb_model.setEditable(True)
        _populate_model_combo(self.cb_model, AVAILABLE_GEMINI_MODELS, cfg.gemini_model)
        form_ai.addRow("主识图/建模模型:", self.cb_model)

        self.cb_qa_model = QComboBox()
        _configure_wide_combo(self.cb_qa_model)
        self.cb_qa_model.setEditable(True)
        self.cb_qa_model.addItems([m for m in AVAILABLE_GEMINI_MODELS if m != AUTO_MODEL_SENTINEL])
        self.cb_qa_model.setCurrentText(cfg.qa_model)
        form_ai.addRow("视觉质检模型:", self.cb_qa_model)

        self.cb_res = QComboBox()
        _configure_wide_combo(self.cb_res)
        self.cb_res.addItems(AVAILABLE_RESOLUTIONS)
        self.cb_res.setCurrentText(cfg.media_resolution)
        form_ai.addRow("图像识图清晰度:", self.cb_res)

        self.cb_think = QComboBox()
        _configure_wide_combo(self.cb_think)
        self.cb_think.addItems(AVAILABLE_THINKING_LEVELS)
        self.cb_think.setCurrentText(cfg.thinking_level)
        form_ai.addRow("思考深度 (thinking_level):", self.cb_think)

        self.sp_retries = QSpinBox()
        self.sp_retries.setRange(0, 5)
        self.sp_retries.setValue(cfg.auto_repair_script_retries)
        form_ai.addRow("自定义脚本自动修复次数:", self.sp_retries)

        self.ed_base_url = QLineEdit(cfg.gemini_base_url)
        self.ed_base_url.setPlaceholderText("可选，默认官方端点（留空）")
        form_ai.addRow("自定义 Base URL:", self.ed_base_url)

        self.ed_proxy = QLineEdit(cfg.http_proxy)
        self.ed_proxy.setPlaceholderText("可选，如 http://127.0.0.1:7890")
        form_ai.addRow("HTTP/HTTPS 代理:", self.ed_proxy)
        tabs.addTab(_wrap_scroll(tab_ai), "Gemini API Key (独立)")

        # ---- Tab 3: Output Location, Export File Types & SolidWorks Templates ----
        tab_sw = QWidget()
        form_sw = QFormLayout(tab_sw)
        _configure_form(form_sw)

        # ---- SW Modeling Machine Decoupling Mode ----
        grp_sw_mode = QGroupBox("SW 建模机解耦与执行模式")
        mode_form = QFormLayout(grp_sw_mode)
        _configure_form(mode_form, nested=True)

        self.cb_sw_execution_mode = QComboBox()
        _configure_wide_combo(self.cb_sw_execution_mode)
        self._sw_mode_keys = list(SW_EXECUTION_MODES.keys())
        for mode_key in self._sw_mode_keys:
            self.cb_sw_execution_mode.addItem(SW_EXECUTION_MODES[mode_key], mode_key)
        m_idx = (
            self._sw_mode_keys.index(cfg.sw_execution_mode)
            if cfg.sw_execution_mode in self._sw_mode_keys
            else 0
        )
        self.cb_sw_execution_mode.setCurrentIndex(m_idx)
        mode_form.addRow("SW 执行模式:", self.cb_sw_execution_mode)

        installed_sw_years: set[int] = set()
        try:
            from ..sw_engine import detect_installed_solidworks_versions

            for entry in detect_installed_solidworks_versions():
                yr = entry.get("year")
                if isinstance(yr, int):
                    installed_sw_years.add(yr)
        except Exception as exc:
            logger.debug("Failed to detect installed SolidWorks versions: %s", exc)

        self.cb_sw_preferred_version = QComboBox()
        _configure_wide_combo(self.cb_sw_preferred_version)
        self._sw_version_keys = list(SW_PREFERRED_VERSIONS.keys())
        for ver_key in self._sw_version_keys:
            label = SW_PREFERRED_VERSIONS[ver_key]
            if ver_key != "auto":
                try:
                    if int(ver_key) in installed_sw_years:
                        label = f"{label} (已安装)"
                except ValueError:
                    pass
            self.cb_sw_preferred_version.addItem(label, ver_key)
        v_idx = (
            self._sw_version_keys.index(cfg.sw_preferred_version)
            if cfg.sw_preferred_version in self._sw_version_keys
            else 0
        )
        self.cb_sw_preferred_version.setCurrentIndex(v_idx)
        mode_form.addRow("目标 SolidWorks 版本:", self.cb_sw_preferred_version)

        if sys.platform != "win32":
            os_mode_hint = QLabel(
                "提示：当前系统（macOS/Linux）不支持本地 SolidWorks COM 接口。"
                "建议切换为「远程 SW 建模机」（连接局域网或云端 Windows 建模机），"
                "或选择「无 SW 模式（仅识图与工艺模式）」。"
            )
            os_mode_hint.setObjectName("mutedLabel")
            os_mode_hint.setWordWrap(True)
            mode_form.addRow(os_mode_hint)

        self.chk_sw_connect_on_startup = QCheckBox(
            "启动软件时自动连接 SolidWorks（默认关闭，推荐按需连接）"
        )
        self.chk_sw_connect_on_startup.setChecked(bool(cfg.sw_connect_on_startup))
        mode_form.addRow(self.chk_sw_connect_on_startup)

        self.grp_sw_remote = QGroupBox("远程 SW 建模机 (局域网 HTTP 派发)")
        remote_form = QFormLayout(self.grp_sw_remote)
        _configure_form(remote_form, nested=True)

        self.ed_sw_remote_url = QLineEdit(cfg.sw_remote_url)
        self.ed_sw_remote_url.setPlaceholderText("例如：http://192.168.1.100:8765")
        remote_form.addRow("建模机地址:", self.ed_sw_remote_url)

        rtok_row = QHBoxLayout()
        self.ed_sw_remote_token = QLineEdit(cfg.sw_remote_token)
        self.ed_sw_remote_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_sw_remote_token.setPlaceholderText("与建模机服务端的 Bearer Token 一致")
        btn_toggle_rtok = QPushButton("显示")
        btn_toggle_rtok.setCheckable(True)
        btn_toggle_rtok.toggled.connect(
            lambda checked: self.ed_sw_remote_token.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        rtok_row.addWidget(self.ed_sw_remote_token, stretch=1)
        rtok_row.addWidget(btn_toggle_rtok)
        remote_form.addRow("访问密钥:", rtok_row)

        rto_row = QHBoxLayout()
        self.sp_sw_remote_timeout = QSpinBox()
        self.sp_sw_remote_timeout.setRange(30, 3600)
        self.sp_sw_remote_timeout.setSingleStep(30)
        self.sp_sw_remote_timeout.setSuffix(" 秒")
        self.sp_sw_remote_timeout.setValue(max(30, min(3600, int(cfg.sw_remote_timeout_sec))))
        self.btn_test_sw_remote = QPushButton("测试远程建模机连通")
        self.btn_test_sw_remote.clicked.connect(self._test_sw_remote)
        rto_row.addWidget(self.sp_sw_remote_timeout)
        rto_row.addStretch()
        rto_row.addWidget(self.btn_test_sw_remote)
        remote_form.addRow("请求超时:", rto_row)

        mode_form.addRow(self.grp_sw_remote)
        form_sw.addRow(grp_sw_mode)
        self.cb_sw_execution_mode.currentIndexChanged.connect(self._sync_sw_mode_groups)
        self._sync_sw_mode_groups()

        mode_spacer = QWidget()
        mode_spacer.setFixedHeight(6)
        form_sw.addRow(mode_spacer)

        self.cb_output_layout_mode = QComboBox()
        _configure_wide_combo(self.cb_output_layout_mode)
        self._output_layout_keys = list(OUTPUT_LAYOUT_MODES.keys())
        for layout_key in self._output_layout_keys:
            self.cb_output_layout_mode.addItem(OUTPUT_LAYOUT_MODES[layout_key], layout_key)
        ol_idx = (
            self._output_layout_keys.index(cfg.output_layout_mode)
            if cfg.output_layout_mode in self._output_layout_keys
            else 0
        )
        self.cb_output_layout_mode.setCurrentIndex(ol_idx)
        self.cb_output_layout_mode.setToolTip(
            "集中输出目录：所有模型/工程图统一输出到主输出文件夹；\n"
            "原图同名子文件夹：在每张原图旁自动创建 <图名>/（含 .bp2sw.json 与隐藏 .preview/），原图只读不修改。"
        )
        form_sw.addRow("输出目录结构:", self.cb_output_layout_mode)

        self.ed_out_dir = QLineEdit(cfg.output_dir)
        form_sw.addRow("主输出文件夹:", self._browse_row(self.ed_out_dir, is_dir=True))

        self.chk_subfolders = QCheckBox("按类型自动分子目录存放 (01_零件_Parts / 03_工程图_Drawings)")
        self.chk_subfolders.setChecked(cfg.use_type_subfolders)
        form_sw.addRow(self.chk_subfolders)

        self.ed_parts_dir = QLineEdit(cfg.parts_output_dir)
        self.ed_parts_dir.setPlaceholderText("可选：单独指定 3D 零件(.SLDPRT/.STEP)保存位置，留空跟随主输出文件夹")
        form_sw.addRow("3D 零件独立目录:", self._browse_row(self.ed_parts_dir, is_dir=True))

        self.ed_drws_dir = QLineEdit(cfg.drawings_output_dir)
        self.ed_drws_dir.setPlaceholderText("可选：单独指定工程图(.SLDDRW/.pdf/.dwg)保存位置，留空跟随主输出文件夹")
        form_sw.addRow("工程图/PDF 独立目录:", self._browse_row(self.ed_drws_dir, is_dir=True))

        export_spacer = QWidget()
        export_spacer.setFixedHeight(6)
        form_sw.addRow(export_spacer)

        # Export file types checkboxes
        grp_export = QGroupBox("生成文件类型")
        exp_grid = QGridLayout(grp_export)
        exp_grid.setContentsMargins(12, 10, 12, 10)
        exp_grid.setHorizontalSpacing(18)
        exp_grid.setVerticalSpacing(8)
        self.chk_exp_prt = QCheckBox("3D 建模 (.SLDPRT)")
        self.chk_exp_prt.setChecked(cfg.export_sldprt)
        self.chk_exp_step = QCheckBox("通用 3D (.STEP)")
        self.chk_exp_step.setChecked(cfg.export_step)
        self.chk_exp_xlsx = QCheckBox("自动更新进度表 (.xlsx)")
        self.chk_exp_xlsx.setChecked(cfg.export_progress_xlsx)
        self.chk_exp_drw = QCheckBox("国标工程图 (.SLDDRW)")
        self.chk_exp_drw.setChecked(cfg.export_slddrw)
        self.chk_exp_pdf = QCheckBox("工程图 PDF (.pdf)")
        self.chk_exp_pdf.setChecked(cfg.export_pdf)
        self.chk_exp_dwg = QCheckBox("AutoCAD 图纸 (.dwg)")
        self.chk_exp_dwg.setChecked(cfg.export_dwg)
        exp_grid.addWidget(self.chk_exp_prt, 0, 0)
        exp_grid.addWidget(self.chk_exp_drw, 0, 1)
        exp_grid.addWidget(self.chk_exp_step, 1, 0)
        exp_grid.addWidget(self.chk_exp_pdf, 1, 1)
        exp_grid.addWidget(self.chk_exp_xlsx, 2, 0)
        exp_grid.addWidget(self.chk_exp_dwg, 2, 1)
        exp_grid.setColumnStretch(2, 1)
        form_sw.addRow(grp_export)

        tip_exp = QLabel(
            "仅勾选 3D 模型（不勾选工程图/PDF/DWG）时，会自动跳过工程图步骤使批量建模提速约 2 倍；\n"
            "勾选 .SLDDRW 时会自动保留其关联的 .SLDPRT 文件，防止工程图丢失参考模型。"
        )
        tip_exp.setObjectName("tipBanner")
        tip_exp.setWordWrap(True)
        tip_exp.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        form_sw.addRow(tip_exp)

        self.ed_part_tpl = QLineEdit(cfg.part_template)
        form_sw.addRow("零件模板 (.prtdot):", self._browse_row(self.ed_part_tpl, "SolidWorks Template (*.prtdot)"))

        self.ed_a3_tpl = QLineEdit(cfg.drawing_a3_template)
        form_sw.addRow("A3 国标工程图模板:", self._browse_row(self.ed_a3_tpl, "SolidWorks Drawing (*.drwdot)"))

        self.ed_a4_tpl = QLineEdit(cfg.drawing_a4_template)
        form_sw.addRow("A4 国标工程图模板:", self._browse_row(self.ed_a4_tpl, "SolidWorks Drawing (*.drwdot)"))

        tpl_action_row = QHBoxLayout()
        self.btn_detect_sw_tpl = QPushButton("自动探测本机模板")
        self.btn_detect_sw_tpl.setIconSize(QSize(14, 14))
        self.btn_detect_sw_tpl.setIcon(
            make_icon(
                "scan",
                self._palette.text_secondary,
                disabled_color=self._palette.text_disabled,
                size=14,
            )
        )
        self.btn_detect_sw_tpl.clicked.connect(self._detect_sw_templates)
        tpl_action_row.addWidget(self.btn_detect_sw_tpl)
        tpl_action_row.addStretch()
        form_sw.addRow("", tpl_action_row)

        self.ed_machine = QLineEdit(cfg.machine_model_default)
        form_sw.addRow("标题栏默认型号:", self.ed_machine)

        # Headless SolidWorks & SaaS worker options
        headless_box = QVBoxLayout()
        headless_box.setContentsMargins(0, 0, 0, 0)
        headless_box.setSpacing(2)
        self.chk_sw_headless = QCheckBox("启用 SolidWorks 无头静默模式")
        self.chk_sw_headless.setChecked(cfg.sw_headless_mode)
        self.chk_sw_headless.setToolTip("隐藏新建文档、屏蔽弹窗，面向 SaaS 批量化。")
        headless_hint = QLabel("隐藏新建文档、屏蔽弹窗，面向 SaaS 批量化。")
        headless_hint.setObjectName("mutedLabel")
        headless_hint.setWordWrap(True)
        headless_hint.setContentsMargins(22, 0, 0, 0)
        headless_box.addWidget(self.chk_sw_headless)
        headless_box.addWidget(headless_hint)
        form_sw.addRow(headless_box)

        self.cb_sw_launch_policy = QComboBox()
        _configure_wide_combo(self.cb_sw_launch_policy)
        self._sw_policy_keys = list(SW_LAUNCH_POLICIES.keys())
        for policy_key in self._sw_policy_keys:
            self.cb_sw_launch_policy.addItem(SW_LAUNCH_POLICIES[policy_key], policy_key)
        pol_idx = (
            self._sw_policy_keys.index(cfg.sw_launch_policy)
            if cfg.sw_launch_policy in self._sw_policy_keys
            else 0
        )
        self.cb_sw_launch_policy.setCurrentIndex(pol_idx)
        form_sw.addRow("SW 实例连接策略:", self.cb_sw_launch_policy)

        self.chk_sw_hide_docs = QCheckBox("隐藏新建文档窗口 (DocumentVisible=False)")
        self.chk_sw_hide_docs.setChecked(cfg.sw_hide_documents)
        form_sw.addRow(self.chk_sw_hide_docs)

        self.chk_sw_headless_previews = QCheckBox("无头模式下导出 3D/工程图预览 PNG")
        self.chk_sw_headless_previews.setChecked(cfg.sw_export_previews_in_headless)
        form_sw.addRow(self.chk_sw_headless_previews)

        self.chk_sw_close_exit = QCheckBox("退出工作台时自动关闭本工具自启的无头 SW 实例")
        self.chk_sw_close_exit.setChecked(cfg.sw_close_on_exit)
        self.chk_sw_close_exit.setToolTip("仅关闭由本工具自行拉起的隐藏实例，绝不会关闭用户已手动打开的桌面 SolidWorks。")
        form_sw.addRow(self.chk_sw_close_exit)

        self.sp_sw_parallel_workers = QSpinBox()
        self.sp_sw_parallel_workers.setRange(1, 4)
        self.sp_sw_parallel_workers.setValue(cfg.sw_parallel_workers)
        self.sp_sw_parallel_workers.setToolTip(
            "设为 2–4 时会自动拉起独立最小化可见 SolidWorks 进程（SLDWORKS.exe /r + ROT PID 精准绑定），\n"
            "同时支持常规 SolidWorks 软件模式与无头静默模式；每个额外实例约占 1–2 GB 内存，\n"
            "交互式打开文件始终由主实例处理。建议 16 GB 内存设 2，32 GB+ 设 3–4。"
        )
        form_sw.addRow("SW 并发建模实例数 (1–4):", self.sp_sw_parallel_workers)

        self.sp_sw_task_timeout = QSpinBox()
        self.sp_sw_task_timeout.setRange(0, 1800)
        self.sp_sw_task_timeout.setSingleStep(30)
        self.sp_sw_task_timeout.setSpecialValueText("0 (不限时)")
        self.sp_sw_task_timeout.setValue(cfg.sw_task_timeout_sec)
        self.sp_sw_task_timeout.setToolTip(
            "单件建模超时防卡死看门狗：独立子实例超过设定秒数无响应时自动回收该子进程并继续后续队列；\n"
            "0 表示不限时，非零有效范围 60–1800 秒（保存时低于 60 的非零值自动归一为 60）。\n"
            "复用您手动打开的主 SolidWorks 窗口时仅发出超时告警，绝不强制关闭。"
        )
        form_sw.addRow("单件建模超时看门狗 (秒):", self.sp_sw_task_timeout)

        self.chk_sw_prefetch = QCheckBox("建模队列运行期间提前并发预生成异形件 SW 脚本（隐藏 AI 等待耗时）")
        self.chk_sw_prefetch.setChecked(cfg.sw_prefetch_custom_scripts)
        form_sw.addRow(self.chk_sw_prefetch)

        tabs.addTab(_wrap_scroll(tab_sw), "SolidWorks 建模机与输出")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("确定")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _detect_sw_templates(self) -> None:
        selected_ver = str(self.cb_sw_preferred_version.currentData() or "auto").strip().lower()
        if selected_ver and selected_ver != "auto":
            try:
                year_val = int(selected_ver)
                detected = detect_solidworks_templates(preferred_year=year_val, max_year=year_val)
            except ValueError:
                detected = detect_solidworks_templates()
        else:
            detected = detect_solidworks_templates()
        mapping = (
            ("part", self.ed_part_tpl, "零件模板"),
            ("a3", self.ed_a3_tpl, "A3 工程图模板"),
            ("a4", self.ed_a4_tpl, "A4 工程图模板"),
        )
        updated_lines = []
        for role, edit, label in mapping:
            found_path = detected.get(role, "")
            if found_path:
                edit.setText(found_path)
                updated_lines.append(f"- {label}: {found_path}")

        if updated_lines:
            year = detected.get("year", "")
            year_label = f"SolidWorks {year}" if year else "SolidWorks"
            QMessageBox.information(
                self,
                "探测成功",
                f"已探测到本机 {year_label} 模板：\n" + "\n".join(updated_lines),
            )
        else:
            QMessageBox.warning(
                self,
                "未检测到模板",
                "未在 ProgramData\\SOLIDWORKS 下检测到可用的 .prtdot / .drwdot 模板文件。\n"
                "请确认已安装 SolidWorks，或手动点击【浏览...】选择模板。",
            )

    def _sync_sw_mode_groups(self) -> None:
        mode = str(self.cb_sw_execution_mode.currentData() or "local")
        self.grp_sw_remote.setVisible(mode == "remote")

    def _detach_remote_probe(self) -> None:
        th = self._remote_probe_thread
        if th is None:
            return
        self._remote_probe_thread = None
        try:
            th.result_ready.disconnect(self._on_sw_remote_probe_done)
        except (TypeError, RuntimeError):
            pass
        if th.isRunning():
            th.setParent(None)
            _RETIRED_PROBE_THREADS.add(th)
            th.finished.connect(lambda _t=th: _RETIRED_PROBE_THREADS.discard(_t))
        else:
            th.deleteLater()

    def _on_sw_remote_probe_done(self, ok: bool, msg: str) -> None:
        self._remote_probe_thread = None
        if not shiboken6.isValid(self):
            return
        self.btn_test_sw_remote.setEnabled(True)
        self.btn_test_sw_remote.setText("测试远程建模机连通")
        if ok:
            QMessageBox.information(self, "连通测试成功", msg)
        else:
            QMessageBox.warning(self, "连通测试失败", msg)

    def _test_sw_remote(self) -> None:
        if self._remote_probe_thread is not None and self._remote_probe_thread.isRunning():
            return
        raw_url = self.ed_sw_remote_url.text().strip()
        try:
            norm_url = validate_remote_url(raw_url, require_non_empty=True)
        except ValueError as exc:
            QMessageBox.warning(self, "远程建模机地址无效", str(exc))
            self.ed_sw_remote_url.setFocus()
            return
        tmp = AppConfig(
            sw_execution_mode="remote",
            sw_remote_url=norm_url,
            sw_remote_token=self.ed_sw_remote_token.text().strip(),
            sw_remote_timeout_sec=self.sp_sw_remote_timeout.value(),
        )
        self.btn_test_sw_remote.setEnabled(False)
        self.btn_test_sw_remote.setText("正在测试...")
        th = _RemoteHealthProbeThread(tmp, parent=self)
        self._remote_probe_thread = th
        th.result_ready.connect(self._on_sw_remote_probe_done)
        th.finished.connect(th.deleteLater)
        th.start()

    def _sync_engine_groups(self) -> None:
        engine = str(self.cb_engine.currentData() or "")
        self.grp_openai.setVisible(engine == "openai_api")
        self.grp_codex.setVisible(engine == "codex_cli")

    def _test_agy_cli(self):
        tmp = AppConfig(agy_cli_path=self.ed_agy_path.text().strip() or "agy")
        ok, msg = AntigravityCLIAgent(tmp).is_available()
        if ok:
            QMessageBox.information(self, "检测成功", f"已找到 Antigravity CLI：\n{msg}")
        else:
            QMessageBox.warning(self, "未检测到 agy CLI", msg)

    def _test_codex_cli(self):
        tmp = AppConfig(codex_cli_path=self.ed_codex_cli_path.text().strip() or "codex")
        ok, msg = CodexCLIAgent(tmp).is_available()
        if ok:
            QMessageBox.information(self, "检测成功", f"已找到 Codex CLI：\n{msg}")
        else:
            QMessageBox.warning(self, "未检测到 Codex CLI", msg)

    def _browse_row(self, line_edit: QLineEdit, file_filter: str = "", is_dir: bool = False) -> QHBoxLayout:
        row = QHBoxLayout()
        btn = QPushButton("浏览...")
        btn.setFixedWidth(72)
        if is_dir:
            btn.clicked.connect(lambda: self._pick_dir(line_edit))
        else:
            btn.clicked.connect(lambda: self._pick_file(line_edit, file_filter))
        row.addWidget(line_edit, stretch=1)
        row.addWidget(btn)
        return row

    def _pick_dir(self, ed: QLineEdit):
        d = QFileDialog.getExistingDirectory(self, "选择文件夹", ed.text())
        if d:
            ed.setText(d)

    def _pick_file(self, ed: QLineEdit, flt: str):
        f, _ = QFileDialog.getOpenFileName(self, "选择文件", ed.text(), flt)
        if f:
            ed.setText(f)

    def _on_accept(self):
        if not any(
            (
                self.chk_exp_prt.isChecked(),
                self.chk_exp_step.isChecked(),
                self.chk_exp_drw.isChecked(),
                self.chk_exp_pdf.isChecked(),
                self.chk_exp_dwg.isChecked(),
            )
        ):
            QMessageBox.warning(self, "请至少选择一种生成类型", "请至少勾选一种要生成的文件类型（如 .SLDPRT / .STEP / .SLDDRW / .pdf / .dwg）。")
            self.tabs.setCurrentIndex(2)
            return

        selected_engine = self.cb_engine.currentData() or "antigravity_cli"
        raw_oai_url = self.ed_openai_base_url.text().strip()
        if selected_engine == "openai_api" or raw_oai_url:
            try:
                resolved_oai_url = AppConfig(openai_base_url=raw_oai_url).resolve_openai_base_url()
            except ValueError as exc:
                QMessageBox.warning(self, "OpenAI Base URL 无效", str(exc))
                self.tabs.setCurrentIndex(0)
                self.ed_openai_base_url.setFocus()
                return
        else:
            resolved_oai_url = "https://api.openai.com/v1"

        self.cfg.theme = self.cb_theme.currentData() or "dark_cad"
        self.cfg.ai_engine = selected_engine
        self.cfg.agy_cli_path = self.ed_agy_path.text().strip() or "agy"
        self.cfg.agy_model = normalize_model_setting(self.cb_agy_model.currentText())
        self.cfg.agy_script_model = normalize_model_setting(self.cb_agy_script_model.currentText())
        self.cfg.agy_agent = self.cb_agy_agent.currentText().strip()
        self.cfg.agy_script_agent = self.cb_agy_script_agent.currentText().strip()
        self.cfg.agy_qa_agent = self.cb_agy_qa_agent.currentText().strip()
        self.cfg.openai_api_key = self.ed_openai_api_key.text().strip()
        self.cfg.openai_base_url = resolved_oai_url
        self.cfg.openai_model = normalize_model_setting(self.cb_openai_model.currentText()) or "gpt-5.4"
        self.cfg.openai_script_model = normalize_model_setting(self.cb_openai_script_model.currentText())
        self.cfg.openai_qa_model = self.cb_openai_qa_model.currentText().strip()
        self.cfg.codex_cli_path = self.ed_codex_cli_path.text().strip() or "codex"
        self.cfg.codex_model = normalize_model_setting(self.cb_codex_model.currentText())
        self.cfg.codex_script_model = normalize_model_setting(self.cb_codex_script_model.currentText())
        self.cfg.codex_qa_model = self.cb_codex_qa_model.currentText().strip()
        self.cfg.auto_build_sw_after_analyze = self.chk_auto_sw.isChecked()
        self.cfg.pregenerate_custom_script_on_analyze = self.chk_pregen_script.isChecked()
        self.cfg.auto_qa_after_sw = self.chk_auto_qa.isChecked()
        self.cfg.auto_skip_non_part_by_filename = self.chk_auto_skip_non_part.isChecked()
        self.cfg.auto_spec_self_check_retries = self.sp_spec_self_check.value()
        self.cfg.auto_qa_repair_rounds = self.sp_qa_repair_rounds.value()
        self.cfg.qa_pass_score_threshold = self.sp_qa_pass_threshold.value()
        self.cfg.qa_acceptance_mode = str(self.cb_qa_acceptance_mode.currentData() or "3d_and_2d")
        self.cfg.auto_escalate_stubborn_rework = self.chk_escalate_stubborn.isChecked()
        self.cfg.auto_check_updates = self.chk_auto_upd.isChecked()
        self.cfg.include_prerelease_updates = self.chk_include_prerelease.isChecked()

        self.cfg.gemini_api_key = self.ed_api_key.text().strip()
        self.cfg.gemini_model = normalize_model_setting(self.cb_model.currentText()) or "gemini-4-neon"
        self.cfg.qa_model = self.cb_qa_model.currentText().strip() or "gemini-helium"
        self.cfg.media_resolution = self.cb_res.currentText()
        self.cfg.thinking_level = self.cb_think.currentText()
        self.cfg.max_gemini_workers = self.sp_workers.value()
        self.cfg.auto_repair_script_retries = self.sp_retries.value()
        self.cfg.gemini_base_url = self.ed_base_url.text().strip()
        self.cfg.http_proxy = self.ed_proxy.text().strip()

        out_dir = self.ed_out_dir.text().strip()
        if not out_dir:
            QMessageBox.warning(self, "路径无效", "请设置有效的主输出文件夹。")
            self.tabs.setCurrentIndex(2)
            return

        self.cfg.output_dir = out_dir
        self.cfg.output_layout_mode = str(self.cb_output_layout_mode.currentData() or "centralized")
        self.cfg.use_type_subfolders = self.chk_subfolders.isChecked()
        self.cfg.parts_output_dir = self.ed_parts_dir.text().strip()
        self.cfg.drawings_output_dir = self.ed_drws_dir.text().strip()
        self.cfg.export_sldprt = self.chk_exp_prt.isChecked()
        self.cfg.export_step = self.chk_exp_step.isChecked()
        self.cfg.export_slddrw = self.chk_exp_drw.isChecked()
        self.cfg.export_pdf = self.chk_exp_pdf.isChecked()
        self.cfg.export_dwg = self.chk_exp_dwg.isChecked()
        self.cfg.export_progress_xlsx = self.chk_exp_xlsx.isChecked()

        self.cfg.part_template = self.ed_part_tpl.text().strip()
        self.cfg.drawing_a3_template = self.ed_a3_tpl.text().strip()
        self.cfg.drawing_a4_template = self.ed_a4_tpl.text().strip()
        self.cfg.machine_model_default = self.ed_machine.text().strip() or "DEMO-100"

        selected_sw_mode = str(self.cb_sw_execution_mode.currentData() or "local")
        raw_sw_remote_url = self.ed_sw_remote_url.text().strip()
        if selected_sw_mode == "remote" or raw_sw_remote_url:
            try:
                resolved_sw_remote_url = validate_remote_url(
                    raw_sw_remote_url,
                    require_non_empty=(selected_sw_mode == "remote"),
                )
            except ValueError as exc:
                QMessageBox.warning(self, "远程 SW 建模机地址无效", str(exc))
                self.tabs.setCurrentIndex(2)
                self.ed_sw_remote_url.setFocus()
                return
        else:
            resolved_sw_remote_url = ""

        self.cfg.sw_execution_mode = selected_sw_mode
        self.cfg.sw_preferred_version = str(self.cb_sw_preferred_version.currentData() or "auto")
        self.cfg.sw_connect_on_startup = self.chk_sw_connect_on_startup.isChecked()
        self.cfg.sw_remote_url = resolved_sw_remote_url
        self.cfg.sw_remote_token = self.ed_sw_remote_token.text().strip()
        self.cfg.sw_remote_timeout_sec = self.sp_sw_remote_timeout.value()
        self.cfg.sw_headless_mode = self.chk_sw_headless.isChecked()
        self.cfg.sw_launch_policy = self.cb_sw_launch_policy.currentData() or "attach_or_spawn"
        self.cfg.sw_hide_documents = self.chk_sw_hide_docs.isChecked()
        self.cfg.sw_export_previews_in_headless = self.chk_sw_headless_previews.isChecked()
        self.cfg.sw_close_on_exit = self.chk_sw_close_exit.isChecked()
        self.cfg.sw_parallel_workers = self.sp_sw_parallel_workers.value()
        raw_timeout = self.sp_sw_task_timeout.value()
        self.cfg.sw_task_timeout_sec = 0 if raw_timeout <= 0 else max(60, min(1800, raw_timeout))
        self.cfg.sw_prefetch_custom_scripts = self.chk_sw_prefetch.isChecked()

        self.cfg.save_preserving_shell_session()
        self.accept()
