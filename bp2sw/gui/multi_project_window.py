"""Multi-project shell window hosting concurrent embeddable MainWindow tabs."""

from __future__ import annotations

import dataclasses
import logging
import os
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import shiboken6
from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig, canonicalize_path
from ..project_store import is_project_package_dir
from ..sw_remote import RemoteSWModelingServer
from ..version import APP_NAME, APP_VERSION
from ..workers import SolidWorksQueueWorker, _SHARED_POOL_CFG_KEYS
from ..antigravity_agent import AntigravityCLIAgent
from ..openai_agent import CodexCLIAgent
from .image_viewer import ImageViewerWidget
from .main_window import MainWindow, _retire_qthread
from .styles import ThemePalette, get_theme_palette
from .update_dialog import UpdateCheckThread, UpdateDialog

logger = logging.getLogger(__name__)


def _norm_pkg_key(path: str) -> str:
    canon = canonicalize_path(path)
    return os.path.normcase(canon) if canon else ""


_CLOSE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
    'fill="none" stroke="currentColor" stroke-width="2.1" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M18 6 6 18"/>'
    '<path d="m6 6 12 12"/>'
    '</svg>'
)
_CLOSE_PM_CACHE: Dict[Tuple[str, int], QPixmap] = {}


def _render_close_pixmap(color: str, size: int = 12) -> QPixmap:
    """Render and cache a crisp HiDPI anti-aliased close icon pixmap."""
    key = (color, size)
    cached = _CLOSE_PM_CACHE.get(key)
    if cached is not None:
        return cached
    svg_xml = _CLOSE_SVG.replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg_xml.encode("utf-8")))
    if not renderer.isValid():
        raise ValueError(f"Invalid close SVG while rendering with color={color!r}")
    dpr = 2.0
    px = max(1, int(round(size * dpr)))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    finally:
        painter.end()
    pm.setDevicePixelRatio(dpr)
    _CLOSE_PM_CACHE[key] = pm
    return pm


def _make_close_icon(normal_color: str, active_color: str, size: int = 12) -> QIcon:
    """Build a QIcon with crisp normal and hover/active close glyphs."""
    icon = QIcon()
    normal_pm = _render_close_pixmap(normal_color, size)
    active_pm = _render_close_pixmap(active_color, size)
    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.On)
    icon.addPixmap(active_pm, QIcon.Mode.Active, QIcon.State.Off)
    icon.addPixmap(active_pm, QIcon.Mode.Active, QIcon.State.On)
    return icon


def _build_shell_tab_qss(palette: ThemePalette) -> str:
    strip_bg = palette.canvas_bg if palette.is_light else palette.log_bg
    inactive_bg = palette.menubar_bg
    active_bg = palette.surface_bg if palette.is_light else palette.btn_bg
    inactive_hover_bg = palette.surface_alt_bg if palette.is_light else palette.btn_hover
    close_hover_bg = "rgba(220, 38, 38, 0.14)" if palette.is_light else "rgba(239, 68, 68, 0.22)"
    close_pressed_bg = "rgba(220, 38, 38, 0.24)" if palette.is_light else "rgba(239, 68, 68, 0.34)"
    return (
        f"QWidget#projectTabStrip {{"
        f"  background-color: {strip_bg};"
        f"  border-bottom: 1px solid {palette.border};"
        f"}}"
        f"QTabBar#projectTabBar {{"
        f"  background: transparent;"
        f"  qproperty-drawBase: 0;"
        f"}}"
        f"QTabBar#projectTabBar::tab {{"
        f"  background-color: {inactive_bg};"
        f"  color: {palette.text_muted};"
        f"  border: 1px solid {palette.border};"
        f"  border-bottom: none;"
        f"  border-top-left-radius: 5px;"
        f"  border-top-right-radius: 5px;"
        f"  padding: 4px 10px 4px 12px;"
        f"  margin-right: 3px;"
        f"  min-width: 112px;"
        f"}}"
        f"QTabBar#projectTabBar::tab:selected {{"
        f"  background-color: {active_bg};"
        f"  color: {palette.text};"
        f"  border-color: {palette.border_strong};"
        f"  border-top: 2px solid #3b82f6;"
        f"  border-bottom: none;"
        f"  font-weight: 600;"
        f"}}"
        f"QTabBar#projectTabBar::tab:hover:!selected {{"
        f"  background-color: {inactive_hover_bg};"
        f"  color: {palette.text};"
        f"}}"
        f"QTabBar#projectTabBar::close-button {{"
        f"  width: 0px;"
        f"  height: 0px;"
        f"  margin: 0px;"
        f"  padding: 0px;"
        f"  border: none;"
        f"  image: none;"
        f"  background: transparent;"
        f"}}"
        f"QToolButton#projectTabCloseBtn {{"
        f"  background-color: transparent;"
        f"  border: none;"
        f"  border-radius: 4px;"
        f"  padding: 2px;"
        f"  margin: 0px 6px 0px 2px;"
        f"}}"
        f"QToolButton#projectTabCloseBtn:hover {{"
        f"  background-color: {close_hover_bg};"
        f"}}"
        f"QToolButton#projectTabCloseBtn:pressed {{"
        f"  background-color: {close_pressed_bg};"
        f"}}"
        f"QToolButton#newProjectTabBtn {{"
        f"  background-color: {palette.btn_bg};"
        f"  color: {palette.text};"
        f"  border: 1px solid {palette.border_strong};"
        f"  border-radius: 5px;"
        f"  padding: 3px 10px;"
        f"  font-size: 12px;"
        f"  font-weight: 500;"
        f"}}"
        f"QToolButton#newProjectTabBtn:hover {{"
        f"  background-color: {palette.btn_hover};"
        f"  border-color: {palette.primary_border};"
        f"}}"
        f"QToolButton#newProjectTabBtn:pressed {{"
        f"  background-color: {palette.btn_pressed};"
        f"}}"
    )


def _iter_menu_actions_recursive(menu: QMenu) -> List[QAction]:
    """Collect all leaf QActions inside `menu` and its nested submenus."""
    out: List[QAction] = []
    for act in menu.actions():
        sub = act.menu()
        if sub is not None:
            out.extend(_iter_menu_actions_recursive(sub))
        else:
            out.append(act)
    return out


class MultiProjectShellWindow(QMainWindow):
    """Top-level desktop shell hosting multiple isolated project tabs over one SW worker."""

    def __init__(
        self,
        *,
        skip_startup_restore: bool = False,
        skip_auto_update_check: bool = False,
        initial_package_paths: Optional[List[str]] = None,
    ) -> None:
        super().__init__()
        self.cfg = AppConfig.load()
        self._skip_startup_restore = bool(skip_startup_restore)
        self._skip_auto_update_check = bool(skip_auto_update_check)
        self._closing: bool = False
        self._syncing_theme: bool = False
        self._update_thread: Optional[UpdateCheckThread] = None
        self._tabs: List[MainWindow] = []
        self._tab_ids: List[str] = []
        self._tab_by_id: Dict[str, MainWindow] = {}
        self._tab_pkg_keys: Dict[str, str] = {}
        self._mirrored_menu_actions: List[QAction] = []
        self._theme_palette: ThemePalette = get_theme_palette(self.cfg.theme)

        AntigravityCLIAgent.reset_cancel()
        CodexCLIAgent.reset_cancel()

        self.shared_sw_worker = SolidWorksQueueWorker(dataclasses.replace(self.cfg))
        self._sw_remote_server: Optional[RemoteSWModelingServer] = None

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.setMinimumSize(1024, 680)
        self.resize(1560, 960)

        self._build_shell_ui()
        self._apply_shell_theme(self.cfg.theme, sync_children=False)
        self._restore_initial_tabs(initial_package_paths)

        if self.cfg.auto_check_updates and not self._skip_auto_update_check:
            QTimer.singleShot(3000, lambda: self._check_for_updates(silent=True))

    # ------------------------------------------------------------------
    # Shell UI
    # ------------------------------------------------------------------
    def _build_shell_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root_vbox = QVBoxLayout(central)
        root_vbox.setContentsMargins(0, 0, 0, 0)
        root_vbox.setSpacing(0)

        self.tab_strip = QWidget(central)
        self.tab_strip.setObjectName("projectTabStrip")
        strip_row = QHBoxLayout(self.tab_strip)
        strip_row.setContentsMargins(8, 3, 8, 0)
        strip_row.setSpacing(6)

        self.project_tab_bar = QTabBar(self.tab_strip)
        self.project_tab_bar.setObjectName("projectTabBar")
        self.project_tab_bar.setTabsClosable(True)
        self.project_tab_bar.setMovable(False)
        self.project_tab_bar.setExpanding(False)
        self.project_tab_bar.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.project_tab_bar.setIconSize(QSize(14, 14))
        self.project_tab_bar.currentChanged.connect(self._on_tab_bar_current_changed)
        self.project_tab_bar.tabCloseRequested.connect(self._on_tab_close_requested)
        strip_row.addWidget(self.project_tab_bar, stretch=1)

        self.btn_add_project_menu = QMenu(self)
        self.btn_add_project_menu.aboutToShow.connect(self._rebuild_add_project_menu)
        self.btn_add_project = QToolButton(self.tab_strip)
        self.btn_add_project.setObjectName("newProjectTabBtn")
        self.btn_add_project.setText("+ 打开/新建项目")
        self.btn_add_project.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_add_project.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_add_project.setMenu(self.btn_add_project_menu)
        self.btn_add_project.setFixedHeight(26)
        strip_row.addWidget(self.btn_add_project, alignment=Qt.AlignmentFlag.AlignVCenter)

        root_vbox.addWidget(self.tab_strip)

        self.stack = QStackedWidget(central)
        root_vbox.addWidget(self.stack, stretch=1)

    def _rebuild_add_project_menu(self) -> None:
        menu = self.btn_add_project_menu
        menu.clear()

        act_open = QAction("打开已有项目包 (.bp2sw)...", self)
        act_open.triggered.connect(self._prompt_open_package_in_new_tab)
        menu.addAction(act_open)

        act_new = QAction("新建设备项目包 (.bp2sw)...", self)
        act_new.triggered.connect(self._prompt_new_package_in_new_tab)
        menu.addAction(act_new)

        act_temp = QAction("新建临时文件夹工作区", self)
        act_temp.triggered.connect(lambda: self.open_project_tab(package_path=None))
        menu.addAction(act_temp)

        menu.addSeparator()
        m_recent = menu.addMenu("最近打开的项目")
        recents = list(self._latest_recent_packages())
        if not recents:
            empty = QAction("(暂无最近项目)", self)
            empty.setEnabled(False)
            m_recent.addAction(empty)
        else:
            for raw_p in recents:
                p = Path(raw_p)
                act_r = QAction(f"{p.name}  ({p.parent})", self)
                act_r.setToolTip(str(p))
                act_r.triggered.connect(lambda _c=False, _path=str(p): self.open_project_tab(package_path=_path))
                m_recent.addAction(act_r)

    def get_sw_remote_server(self) -> Optional[RemoteSWModelingServer]:
        return self._sw_remote_server

    def set_sw_remote_server(self, server: Optional[RemoteSWModelingServer]) -> None:
        self._sw_remote_server = server

    def sync_shared_sw_config(
        self,
        source_cfg: AppConfig,
        *,
        exclude_project_id: str = "",
    ) -> None:
        """Keep shared SW pool/execution-mode fields synchronized across all live tabs."""
        shared_updates = {key: getattr(source_cfg, key) for key in _SHARED_POOL_CFG_KEYS}
        for win in self._tabs:
            if not shiboken6.isValid(win):
                continue
            if exclude_project_id and win.project_id == exclude_project_id:
                continue
            win.cfg = dataclasses.replace(win.cfg, **shared_updates)
            win._sw_target_workers = max(1, int(win.cfg.sw_parallel_workers))
            win._refresh_sw_status_display()

    def _latest_recent_packages(self) -> List[str]:
        active = self.active_window()
        if active is not None:
            return list(active.cfg.recent_packages or self.cfg.recent_packages or [])
        return list(self.cfg.recent_packages or [])

    # ------------------------------------------------------------------
    # Tab Lifecycle & Duplicate-Open Protection
    # ------------------------------------------------------------------
    def _restore_initial_tabs(self, initial_package_paths: Optional[List[str]]) -> None:
        candidates: List[str] = []
        if initial_package_paths is not None:
            candidates = [p for p in initial_package_paths if str(p or "").strip()]
        elif not self._skip_startup_restore:
            candidates = [p for p in (self.cfg.open_project_tabs or []) if str(p or "").strip()]

        opened_count = 0
        for raw_p in candidates:
            canon = canonicalize_path(raw_p)
            if not canon or not is_project_package_dir(Path(canon)):
                continue
            self.open_project_tab(package_path=canon, persist_session=False)
            opened_count += 1

        if opened_count == 0:
            fallback_pkg = ""
            if not self._skip_startup_restore:
                cand_active = canonicalize_path(self.cfg.active_package_path or "")
                if cand_active and is_project_package_dir(Path(cand_active)):
                    fallback_pkg = cand_active
            self.open_project_tab(
                package_path=fallback_pkg or None,
                skip_startup_restore=self._skip_startup_restore or (not fallback_pkg),
                persist_session=False,
            )

        if (
            initial_package_paths is None
            and not self._skip_startup_restore
            and self._tabs
        ):
            target_idx = max(0, min(len(self._tabs) - 1, int(self.cfg.active_project_tab_index or 0)))
            self.project_tab_bar.setCurrentIndex(target_idx)
            self.stack.setCurrentIndex(target_idx)
            self._sync_menu_bar_for_active()
            self._update_shell_title()

        self._persist_session_state()

    def tab_count(self) -> int:
        return len(self._tabs)

    def active_window(self) -> Optional[MainWindow]:
        idx = self.project_tab_bar.currentIndex()
        if 0 <= idx < len(self._tabs):
            return self._tabs[idx]
        return None

    def find_tab_index_by_package(self, package_path: str) -> int:
        target_key = _norm_pkg_key(package_path)
        if not target_key:
            return -1
        for idx, win in enumerate(self._tabs):
            if win._active_package is not None:
                if _norm_pkg_key(str(win._active_package.root)) == target_key:
                    return idx
        return -1

    def open_project_tab(
        self,
        package_path: Optional[str] = None,
        *,
        skip_startup_restore: bool = True,
        persist_session: bool = True,
        switch_to: bool = True,
    ) -> MainWindow:
        """Open a package or blank workspace tab, reusing existing tab on duplicate package path."""
        canon_pkg = ""
        if package_path and str(package_path).strip():
            canon_pkg = canonicalize_path(package_path)
            existing_idx = self.find_tab_index_by_package(canon_pkg)
            if existing_idx >= 0:
                if switch_to:
                    self.project_tab_bar.setCurrentIndex(existing_idx)
                    self.stack.setCurrentIndex(existing_idx)
                    self._sync_menu_bar_for_active()
                    self._update_shell_title()
                return self._tabs[existing_idx]

        project_id = f"proj_{uuid.uuid4().hex[:8]}"
        win = MainWindow(
            embedded_in_shell=True,
            project_id=project_id,
            shared_sw_worker=self.shared_sw_worker,
            initial_package_path=canon_pkg or None,
            skip_startup_restore=skip_startup_restore if not canon_pkg else True,
            skip_auto_update_check=True,
        )
        win.sync_theme(self._theme_palette.id)
        win.project_tab_meta_changed.connect(self._on_child_tab_meta_changed)
        win.open_project_in_new_tab_requested.connect(self._on_child_open_in_new_tab)
        win.new_project_tab_requested.connect(self._on_child_new_tab_requested)
        win.close_current_tab_requested.connect(self._on_child_close_current_tab)
        win.exit_application_requested.connect(self.close)
        win.theme_changed.connect(self._on_child_theme_changed)

        self._tabs.append(win)
        self._tab_ids.append(project_id)
        self._tab_by_id[project_id] = win
        self._tab_pkg_keys[project_id] = (
            _norm_pkg_key(str(win._active_package.root))
            if win._active_package is not None
            else ""
        )
        self.stack.addWidget(win)

        _pid, title, badge, tooltip = win.get_tab_meta()
        tab_text = f"{title} · {badge}" if badge else title
        idx = self.project_tab_bar.addTab(tab_text)
        self.project_tab_bar.setTabToolTip(idx, tooltip)
        self.project_tab_bar.setTabButton(
            idx,
            QTabBar.ButtonPosition.RightSide,
            self._create_tab_close_button(),
        )

        if switch_to:
            self.project_tab_bar.setCurrentIndex(idx)
            self.stack.setCurrentIndex(idx)
        self._refresh_tab_close_buttons()
        self._sync_menu_bar_for_active()
        self._update_shell_title()
        if persist_session:
            self._persist_session_state()
        return win

    def close_project_tab(self, index: int, *, confirm: bool = True) -> bool:
        """Close the project tab at `index`, keeping at least one workspace tab open unless shutting down."""
        if not (0 <= index < len(self._tabs)):
            return False
        win = self._tabs[index]
        if confirm and win.has_running_jobs():
            ans = QMessageBox.question(
                self,
                "关闭项目标签页",
                f"标签页「{win.get_tab_meta()[1]}」仍有后台任务正在运行。\n关闭将取消该标签页的任务并保存进度，是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return False

        pid = self._tab_ids[index]
        win.close_for_shell()
        self._tabs.pop(index)
        self._tab_ids.pop(index)
        self._tab_by_id.pop(pid, None)
        self._tab_pkg_keys.pop(pid, None)
        self.stack.removeWidget(win)
        self.project_tab_bar.removeTab(index)

        if not self._tabs and not self._closing:
            self.open_project_tab(package_path=None, skip_startup_restore=True, persist_session=False)

        self._refresh_tab_close_buttons()
        self._sync_menu_bar_for_active()
        self._update_shell_title()
        if not self._closing:
            self._persist_session_state()
        return True

    def _prompt_open_package_in_new_tab(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        folder = QFileDialog.getExistingDirectory(
            self,
            "选择要打开的设备项目包 (.bp2sw)",
            self.cfg.last_import_dir,
        )
        if not folder:
            return
        self.open_project_tab(package_path=folder)

    def _prompt_new_package_in_new_tab(self) -> None:
        win = self.open_project_tab(package_path=None, skip_startup_restore=True)
        win._ui_create_project_package()

    # ------------------------------------------------------------------
    # Unified Menu Bar Mirroring (Zero Double Menu Bar, Zero Ambiguous Shortcuts)
    # ------------------------------------------------------------------
    def _sync_menu_bar_for_active(self) -> None:
        mb = self.menuBar()
        for act in self._mirrored_menu_actions:
            mb.removeAction(act)
        self._mirrored_menu_actions.clear()

        active = self.active_window()
        for win in self._tabs:
            is_active = win is active
            ctx = Qt.ShortcutContext.WindowShortcut if is_active else Qt.ShortcutContext.WidgetShortcut
            for top_act in win.menuBar().actions():
                sub = top_act.menu()
                if sub is not None:
                    for leaf in _iter_menu_actions_recursive(sub):
                        if leaf.objectName() == "keep_widget_shortcut":
                            continue
                        if leaf.shortcut().isEmpty():
                            continue
                        if leaf.text() == "移除选中任务":
                            leaf.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
                            continue
                        leaf.setShortcutContext(ctx)
                if is_active:
                    if sub is not None:
                        added = mb.addMenu(sub)
                        if added is not None:
                            self._mirrored_menu_actions.append(added)

    # ------------------------------------------------------------------
    # Child Signal Slots
    # ------------------------------------------------------------------
    def _close_button_icon(self, *, selected: bool) -> QIcon:
        p = self._theme_palette
        normal = p.text_secondary if selected else p.text_muted
        active = p.danger if p.is_light else p.danger_border
        return _make_close_icon(normal, active, size=11)

    def _create_tab_close_button(self) -> QToolButton:
        btn = QToolButton(self.project_tab_bar)
        btn.setObjectName("projectTabCloseBtn")
        btn.setAutoRaise(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setToolTip("关闭项目标签页")
        btn.setFixedSize(26, 18)
        btn.setIconSize(QSize(11, 11))
        btn.setIcon(self._close_button_icon(selected=False))
        btn.clicked.connect(self._on_tab_close_button_clicked)
        return btn

    def _refresh_tab_close_buttons(self) -> None:
        current_idx = self.project_tab_bar.currentIndex()
        for i in range(self.project_tab_bar.count()):
            btn = self.project_tab_bar.tabButton(i, QTabBar.ButtonPosition.RightSide)
            if isinstance(btn, QToolButton) and shiboken6.isValid(btn):
                btn.setIcon(self._close_button_icon(selected=(i == current_idx)))

    def _on_tab_close_button_clicked(self) -> None:
        sender = self.sender()
        if not isinstance(sender, QToolButton) or not shiboken6.isValid(sender):
            return
        for i in range(self.project_tab_bar.count()):
            if self.project_tab_bar.tabButton(i, QTabBar.ButtonPosition.RightSide) is sender:
                self.project_tab_bar.tabCloseRequested.emit(i)
                return

    def _on_tab_bar_current_changed(self, index: int) -> None:
        self._refresh_tab_close_buttons()
        if 0 <= index < len(self._tabs):
            self.stack.setCurrentIndex(index)
            self._sync_menu_bar_for_active()
            self._update_shell_title()
            if not self._closing:
                self._persist_session_state()

    def _on_tab_close_requested(self, index: int) -> None:
        self.close_project_tab(index, confirm=True)

    def _on_child_tab_meta_changed(self, project_id: str, title: str, badge: str, tooltip: str) -> None:
        if project_id not in self._tab_by_id:
            return
        try:
            idx = self._tab_ids.index(project_id)
        except ValueError:
            return
        tab_text = f"{title} · {badge}" if badge else title
        self.project_tab_bar.setTabText(idx, tab_text)
        self.project_tab_bar.setTabToolTip(idx, tooltip)
        if idx == self.project_tab_bar.currentIndex():
            self._update_shell_title()
        win = self._tab_by_id.get(project_id)
        new_pkg_key = (
            _norm_pkg_key(str(win._active_package.root))
            if (win is not None and win._active_package is not None)
            else ""
        )
        if self._tab_pkg_keys.get(project_id, "") != new_pkg_key:
            self._tab_pkg_keys[project_id] = new_pkg_key
            if not self._closing:
                self._persist_session_state()

    def _on_child_open_in_new_tab(self, package_path: str) -> None:
        self.open_project_tab(package_path=package_path)

    def _on_child_new_tab_requested(self, package_path: str) -> None:
        self.open_project_tab(package_path=package_path or None, skip_startup_restore=True)

    def _on_child_close_current_tab(self) -> None:
        idx = self.project_tab_bar.currentIndex()
        if idx >= 0:
            self.close_project_tab(idx, confirm=True)

    def _on_child_theme_changed(self, theme_id: str) -> None:
        if self._syncing_theme:
            return
        self._apply_shell_theme(theme_id, sync_children=True)

    def _apply_shell_theme(self, theme_id: str, *, sync_children: bool = True) -> None:
        self._syncing_theme = True
        try:
            palette = get_theme_palette(theme_id)
            self._theme_palette = palette
            self.cfg.theme = palette.id
            self.tab_strip.setStyleSheet(_build_shell_tab_qss(palette))
            self._refresh_tab_close_buttons()
            if sync_children:
                for win in self._tabs:
                    if shiboken6.isValid(win):
                        win.sync_theme(palette.id)
        finally:
            self._syncing_theme = False

    def _update_shell_title(self) -> None:
        active = self.active_window()
        if active is not None:
            _pid, title, _badge, _tooltip = active.get_tab_meta()
            self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} — {title}")
        else:
            self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")

    # ------------------------------------------------------------------
    # Session Persistence
    # ------------------------------------------------------------------
    def _collect_open_package_paths(self) -> Tuple[List[str], int]:
        paths: List[str] = []
        active_idx = max(0, self.project_tab_bar.currentIndex())
        new_active_idx = 0
        for idx, win in enumerate(self._tabs):
            if win._active_package is not None:
                canon = canonicalize_path(str(win._active_package.root))
                if canon:
                    if idx == active_idx:
                        new_active_idx = len(paths)
                    paths.append(canon)
        return paths, new_active_idx

    def _persist_session_state(self) -> None:
        try:
            cfg = AppConfig.load()
            open_paths, active_idx = self._collect_open_package_paths()
            cfg.open_project_tabs = open_paths
            cfg.active_project_tab_index = active_idx
            cfg.theme = self._theme_palette.id
            # Merge recent packages from active tab if available
            active = self.active_window()
            if active is not None and active.cfg.recent_packages:
                for p in reversed(active.cfg.recent_packages):
                    cfg.record_recent_package(p)
            cfg.save()
            self.cfg = cfg
        except Exception as exc:
            logger.warning("Failed persisting multi-project session state: %s", exc)

    # ------------------------------------------------------------------
    # Single Shell-Level Auto Update Check
    # ------------------------------------------------------------------
    def _check_for_updates(self, silent: bool = False) -> None:
        if self._update_thread is not None and self._update_thread.isRunning():
            return
        th = UpdateCheckThread(
            http_proxy=self.cfg.http_proxy,
            include_prereleases=self.cfg.include_prerelease_updates,
            parent=self,
        )
        self._update_thread = th

        def _on_done(has_update: bool, info, msg: str) -> None:
            self._update_thread = None
            if self._closing or not shiboken6.isValid(self):
                return
            if not has_update or info is None:
                if not silent and msg:
                    QMessageBox.information(self, "检查更新", msg)
                return
            dlg = UpdateDialog(
                info,
                http_proxy=self.cfg.http_proxy,
                parent=self,
                palette=self._theme_palette,
            )
            dlg.restart_requested.connect(self.close)
            try:
                dlg.exec()
            finally:
                dlg.deleteLater()

        th.result_ready.connect(_on_done)
        th.start()

    # ------------------------------------------------------------------
    # Unified Shutdown
    # ------------------------------------------------------------------
    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:
            super().closeEvent(event)
            return

        running_titles = [
            win.get_tab_meta()[1] for win in self._tabs if win.has_running_jobs()
        ]
        if running_titles:
            joined = "、".join(running_titles[:4])
            ans = QMessageBox.question(
                self,
                "退出程序确认",
                f"以下项目仍有后台任务正在运行：{joined}\n退出将取消全部在途任务并保存当前进度，是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

        self._closing = True
        self._persist_session_state()

        if self._update_thread is not None:
            upd = self._update_thread
            self._update_thread = None
            if upd.isRunning() and not upd.wait(1500):
                _retire_qthread(upd)

        AntigravityCLIAgent.cancel_all_running()
        CodexCLIAgent.cancel_all_running()

        for win in list(self._tabs):
            if shiboken6.isValid(win):
                win.save_and_prepare_close()
        self._tabs.clear()
        self._tab_ids.clear()
        self._tab_by_id.clear()
        self._tab_pkg_keys.clear()

        ImageViewerWidget.shutdown_preview_pool(timeout_ms=1500)

        if self._sw_remote_server is not None:
            try:
                self._sw_remote_server.stop(timeout=4.0)
            except Exception as exc:
                logger.warning("Failed stopping remote SW modeling server on exit: %s", exc)
            self._sw_remote_server = None

        if self.shared_sw_worker.isRunning():
            stopped = self.shared_sw_worker.shutdown(4000)
            if stopped is False:
                _retire_qthread(self.shared_sw_worker)

        super().closeEvent(event)
