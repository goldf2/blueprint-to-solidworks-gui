"""Workspace & import mode wizard dialog (Project Package vs Temporary Folder Mode)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional, Sequence

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..config import canonicalize_path
from ..project_store import is_project_package_dir
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette


def _filter_valid_recent_packages(recent_packages: Sequence[str]) -> List[str]:
    """Return deduplicated existing `.bp2sw` project package directories."""
    valid: List[str] = []
    seen: set[str] = set()
    for raw in recent_packages:
        if not isinstance(raw, str):
            continue
        canon = canonicalize_path(raw)
        if not canon:
            continue
        try:
            key = os.path.normcase(canon)
            if key in seen:
                continue
            if not is_project_package_dir(Path(canon)):
                continue
        except (OSError, ValueError):
            continue
        seen.add(key)
        valid.append(canon)
    return valid


class WorkspaceWizardDialog(QDialog):
    """Startup & on-demand wizard for choosing Project Package Mode or Temporary Folder Mode."""

    def __init__(
        self,
        *,
        active_package_path: str = "",
        active_task_count: int = 0,
        recent_packages: Sequence[str] = (),
        show_on_startup: bool = True,
        standalone_output_dir: str = "",
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._active_package_path: str = (active_package_path or "").strip()
        self._active_task_count: int = max(0, int(active_task_count))
        self._recent_packages: List[str] = _filter_valid_recent_packages(recent_packages)
        self._show_on_startup_init: bool = bool(show_on_startup)
        self._standalone_output_dir: str = (standalone_output_dir or "").strip()

        self.selected_action: str = ""
        self.selected_recent_path: str = ""

        self.setWindowTitle("工作区与导入向导")
        self.setMinimumSize(760, 500)
        self.resize(860, 560)

        self._build_ui()

    def show_on_startup(self) -> bool:
        """Return whether the startup wizard checkbox is currently checked."""
        return bool(self.chk_show_startup.isChecked())

    def _build_ui(self) -> None:
        pal = self._palette
        fg = pal.text_secondary
        dis = pal.text_disabled
        white = "#ffffff"

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Header
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(10)
        lbl_hdr_icon = QLabel()
        lbl_hdr_icon.setPixmap(make_icon("compass", pal.primary_border, size=24).pixmap(24, 24))
        lbl_hdr_icon.setFixedSize(26, 26)
        hdr_row.addWidget(lbl_hdr_icon, alignment=Qt.AlignmentFlag.AlignTop)

        hdr_text = QVBoxLayout()
        hdr_text.setSpacing(3)
        self.lbl_title = QLabel("工作区与导入向导")
        self.lbl_title.setObjectName("wizardTitle")
        self.lbl_subtitle = QLabel(
            "请明确本次工作的保存方式：创建/打开设备项目包（自动归档原图），或临时转换现有目录（不复制原图）。"
        )
        self.lbl_subtitle.setObjectName("mutedLabel")
        self.lbl_subtitle.setWordWrap(True)
        hdr_text.addWidget(self.lbl_title)
        hdr_text.addWidget(self.lbl_subtitle)
        hdr_row.addLayout(hdr_text, stretch=1)
        root.addLayout(hdr_row)

        # Optional Current Session Strip
        self.session_strip = QFrame()
        self.session_strip.setObjectName("wizardSessionStrip")
        strip_row = QHBoxLayout(self.session_strip)
        strip_row.setContentsMargins(12, 8, 12, 8)
        strip_row.setSpacing(10)
        if self._active_package_path:
            session_text = (
                f"当前会话：设备项目包 {Path(self._active_package_path).name}"
                f"（共 {self._active_task_count} 项图纸）"
            )
        else:
            session_text = f"当前会话：临时/目录模式（共 {self._active_task_count} 项图纸）"
        self.lbl_session_info = QLabel(session_text)
        self.lbl_session_info.setWordWrap(True)
        self.btn_continue = QPushButton("继续当前工作区")
        self.btn_continue.setIconSize(QSize(14, 14))
        self.btn_continue.setIcon(make_icon("check", fg, disabled_color=dis, size=14))
        self.btn_continue.clicked.connect(lambda: self._choose_action("continue"))
        strip_row.addWidget(self.lbl_session_info, stretch=1)
        strip_row.addWidget(self.btn_continue)
        has_active_session = bool(self._active_package_path) or self._active_task_count > 0
        self.session_strip.setVisible(has_active_session)
        root.addWidget(self.session_strip)

        # Two equal-width mode cards
        cards_row = QHBoxLayout()
        cards_row.setSpacing(14)

        # === Left Card: Mode A (Project Package) ===
        self.card_package = QFrame()
        self.card_package.setObjectName("wizardCardPrimary")
        pkg_v = QVBoxLayout(self.card_package)
        pkg_v.setContentsMargins(14, 14, 14, 14)
        pkg_v.setSpacing(10)

        pkg_hdr = QHBoxLayout()
        pkg_hdr.setSpacing(8)
        lbl_pkg_ico = QLabel()
        lbl_pkg_ico.setPixmap(make_icon("package", pal.success_border, size=18).pixmap(18, 18))
        lbl_pkg_ico.setFixedSize(20, 20)
        lbl_pkg_title = QLabel("模式 A：设备项目包 (.bp2sw) · 推荐")
        lbl_pkg_title.setObjectName("wizardCardTitle")
        lbl_pkg_title.setWordWrap(True)
        pkg_hdr.addWidget(lbl_pkg_ico)
        pkg_hdr.addWidget(lbl_pkg_title, stretch=1)
        pkg_v.addLayout(pkg_hdr)

        lbl_pkg_desc = QLabel(
            "• 新导入图纸自动复制归档到包内 00_原始图纸_Sources\\\n"
            "• 内置 SQLite 数据库 + MD5 校验 + 自动滚动备份\n"
            "• 项目包即普通文件夹，SolidWorks 可直接打开，支持 ZIP 导出"
        )
        lbl_pkg_desc.setObjectName("wizardCardBody")
        lbl_pkg_desc.setWordWrap(True)
        pkg_v.addWidget(lbl_pkg_desc)

        self.btn_new_pkg_import = QPushButton("新建项目包并导入图纸...")
        self.btn_new_pkg_import.setObjectName("primaryBtn")
        self.btn_new_pkg_import.setFixedHeight(34)
        self.btn_new_pkg_import.setIconSize(QSize(15, 15))
        self.btn_new_pkg_import.setIcon(make_icon("package", white, disabled_color=dis, size=15))
        self.btn_new_pkg_import.clicked.connect(lambda: self._choose_action("new_package_import"))
        pkg_v.addWidget(self.btn_new_pkg_import)

        self.btn_new_pkg_empty = QPushButton("新建空项目包...")
        self.btn_new_pkg_empty.setFixedHeight(32)
        self.btn_new_pkg_empty.setIconSize(QSize(14, 14))
        self.btn_new_pkg_empty.setIcon(make_icon("database", fg, disabled_color=dis, size=14))
        self.btn_new_pkg_empty.clicked.connect(lambda: self._choose_action("new_package_empty"))
        pkg_v.addWidget(self.btn_new_pkg_empty)

        self.btn_open_pkg = QPushButton("打开已有项目包 (.bp2sw)...")
        self.btn_open_pkg.setFixedHeight(32)
        self.btn_open_pkg.setIconSize(QSize(14, 14))
        self.btn_open_pkg.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_open_pkg.clicked.connect(lambda: self._choose_action("open_package"))
        pkg_v.addWidget(self.btn_open_pkg)

        # Recent packages sub-section
        recent_hdr = QHBoxLayout()
        recent_hdr.setSpacing(6)
        lbl_clock_ico = QLabel()
        lbl_clock_ico.setPixmap(make_icon("clock", pal.text_muted, size=14).pixmap(14, 14))
        lbl_clock_ico.setFixedSize(16, 16)
        lbl_recent = QLabel("最近打开的项目包")
        lbl_recent.setObjectName("mutedLabel")
        recent_hdr.addWidget(lbl_clock_ico)
        recent_hdr.addWidget(lbl_recent, stretch=1)
        pkg_v.addLayout(recent_hdr)

        self.list_recent = QListWidget()
        self.list_recent.setObjectName("recentPackageList")
        self.list_recent.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_recent.setMinimumHeight(110)
        self.list_recent.setIconSize(QSize(14, 14))
        self.list_recent.itemSelectionChanged.connect(self._sync_recent_button)
        self.list_recent.itemDoubleClicked.connect(self._on_recent_double_clicked)

        if self._recent_packages:
            pkg_item_icon = make_icon("package", fg, disabled_color=dis, size=14)
            for p_str in self._recent_packages:
                p_obj = Path(p_str)
                item = QListWidgetItem(pkg_item_icon, f"{p_obj.name}  ({p_obj.parent})")
                item.setData(Qt.ItemDataRole.UserRole, p_str)
                item.setToolTip(p_str)
                self.list_recent.addItem(item)
        else:
            empty_item = QListWidgetItem("暂无最近打开的项目包")
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setData(Qt.ItemDataRole.UserRole, "")
            self.list_recent.addItem(empty_item)
        pkg_v.addWidget(self.list_recent, stretch=1)

        self.btn_open_recent = QPushButton("打开选中项目包")
        self.btn_open_recent.setFixedHeight(30)
        self.btn_open_recent.setIconSize(QSize(14, 14))
        self.btn_open_recent.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_open_recent.setEnabled(False)
        self.btn_open_recent.clicked.connect(self._open_selected_recent)
        pkg_v.addWidget(self.btn_open_recent)

        cards_row.addWidget(self.card_package, stretch=1)

        # === Right Card: Mode B (Temporary / Folder Mode) ===
        self.card_temp = QFrame()
        self.card_temp.setObjectName("wizardCard")
        tmp_v = QVBoxLayout(self.card_temp)
        tmp_v.setContentsMargins(14, 14, 14, 14)
        tmp_v.setSpacing(10)

        tmp_hdr = QHBoxLayout()
        tmp_hdr.setSpacing(8)
        lbl_tmp_ico = QLabel()
        lbl_tmp_ico.setPixmap(make_icon("folder-open", pal.primary_border, size=18).pixmap(18, 18))
        lbl_tmp_ico.setFixedSize(20, 20)
        lbl_tmp_title = QLabel("模式 B：临时转换 / 现有目录模式")
        lbl_tmp_title.setObjectName("wizardCardTitle")
        lbl_tmp_title.setWordWrap(True)
        tmp_hdr.addWidget(lbl_tmp_ico)
        tmp_hdr.addWidget(lbl_tmp_title, stretch=1)
        tmp_v.addLayout(tmp_hdr)

        lbl_tmp_desc = QLabel(
            "• 原始图纸保留在原目录，不会复制原图\n"
            "• 仅在原目录旁写入轻量化 .bp2sw_folder.json（MD5 与规格缓存）\n"
            "• 3D 模型与工程图导出到输出目录，随时可一键打包为项目包"
        )
        lbl_tmp_desc.setObjectName("wizardCardBody")
        lbl_tmp_desc.setWordWrap(True)
        tmp_v.addWidget(lbl_tmp_desc)

        self.lbl_standalone_output = QLabel(
            f"当前输出目录：{self._standalone_output_dir}" if self._standalone_output_dir else ""
        )
        self.lbl_standalone_output.setObjectName("storageHintLabel")
        self.lbl_standalone_output.setWordWrap(True)
        self.lbl_standalone_output.setVisible(bool(self._standalone_output_dir))
        tmp_v.addWidget(self.lbl_standalone_output)

        self.btn_temp_folder = QPushButton("选择文件夹临时转换...")
        self.btn_temp_folder.setObjectName("successBtn")
        self.btn_temp_folder.setFixedHeight(34)
        self.btn_temp_folder.setIconSize(QSize(15, 15))
        self.btn_temp_folder.setIcon(make_icon("folder", white, disabled_color=dis, size=15))
        self.btn_temp_folder.clicked.connect(lambda: self._choose_action("temp_import_folder"))
        tmp_v.addWidget(self.btn_temp_folder)

        self.btn_temp_files = QPushButton("选择单张/多张图纸临时转换...")
        self.btn_temp_files.setFixedHeight(32)
        self.btn_temp_files.setIconSize(QSize(14, 14))
        self.btn_temp_files.setIcon(make_icon("import", fg, disabled_color=dis, size=14))
        self.btn_temp_files.clicked.connect(lambda: self._choose_action("temp_import_files"))
        tmp_v.addWidget(self.btn_temp_files)

        self.btn_temp_enter = QPushButton("进入临时工作区")
        self.btn_temp_enter.setFixedHeight(32)
        self.btn_temp_enter.setIconSize(QSize(14, 14))
        self.btn_temp_enter.setIcon(make_icon("folder-open", fg, disabled_color=dis, size=14))
        self.btn_temp_enter.clicked.connect(lambda: self._choose_action("temp_enter"))
        tmp_v.addWidget(self.btn_temp_enter)

        tmp_v.addStretch(1)
        cards_row.addWidget(self.card_temp, stretch=1)
        root.addLayout(cards_row, stretch=1)

        # Footer row
        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.chk_show_startup = QCheckBox("每次启动软件时显示此工作区向导")
        self.chk_show_startup.setChecked(self._show_on_startup_init)
        footer.addWidget(self.chk_show_startup)
        footer.addStretch(1)

        self.btn_close = QPushButton("关闭")
        self.btn_close.setFixedHeight(30)
        self.btn_close.clicked.connect(self.reject)
        footer.addWidget(self.btn_close)
        root.addLayout(footer)

    def _choose_action(self, action: str) -> None:
        self.selected_action = action
        self.selected_recent_path = ""
        self.accept()

    def _current_recent_path(self) -> str:
        items = self.list_recent.selectedItems()
        if not items:
            return ""
        raw = items[0].data(Qt.ItemDataRole.UserRole)
        return str(raw).strip() if raw else ""

    def _sync_recent_button(self) -> None:
        self.btn_open_recent.setEnabled(bool(self._current_recent_path()))

    def _on_recent_double_clicked(self, item: QListWidgetItem) -> None:
        raw = item.data(Qt.ItemDataRole.UserRole)
        path = str(raw).strip() if raw else ""
        if not path:
            return
        self.selected_action = "open_recent"
        self.selected_recent_path = path
        self.accept()

    def _open_selected_recent(self) -> None:
        path = self._current_recent_path()
        if not path:
            return
        self.selected_action = "open_recent"
        self.selected_recent_path = path
        self.accept()
