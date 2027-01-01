"""Multi-theme industrial CAD stylesheet system for PySide6."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class ThemePalette:
    id: str
    label: str
    is_light: bool

    # Base surfaces & borders
    window_bg: str
    menubar_bg: str
    chrome_bg: str
    surface_bg: str
    surface_alt_bg: str
    editor_bg: str
    log_bg: str
    canvas_bg: str
    border: str
    border_strong: str
    divider: str

    # Controls
    btn_bg: str
    btn_hover: str
    btn_pressed: str
    btn_disabled_bg: str
    btn_disabled_border: str
    hover_subtle: str

    # Typography
    text: str
    text_secondary: str
    text_muted: str
    text_disabled: str
    group_title: str

    # Brand & semantic accents
    primary: str
    primary_hover: str
    primary_border: str
    success: str
    success_hover: str
    success_border: str
    danger: str
    danger_hover: str
    danger_border: str
    accent: str
    accent_hover: str
    accent_border: str
    info_text: str

    # Banners & semantic chips
    banner_bg: str
    banner_border: str
    banner_fg: str
    tip_bg: str
    tip_border: str
    tip_fg: str
    chip_bg: str
    chip_fg: str
    chip_border: str
    badge_sel_bg: str
    badge_sel_fg: str
    selection_bg: str
    selection_fg: str
    update_badge_bg: str
    update_badge_fg: str
    update_badge_border: str

    # Table status badges (bg, fg)
    badge_ok_bg: str
    badge_ok_fg: str
    badge_err_bg: str
    badge_err_fg: str
    badge_run_bg: str
    badge_run_fg: str
    badge_warn_bg: str
    badge_warn_fg: str
    badge_skip_bg: str
    badge_skip_fg: str

    # Status indicator dots & scrollbars
    progress_chunk: str
    sw_ok: str
    sw_err: str
    sw_idle: str
    scroll_handle: str
    scroll_handle_hover: str


THEME_ORDER: Tuple[str, ...] = (
    "dark_cad",
    "solidworks_light",
    "graphite_pro",
    "blueprint_slate",
)

THEMES: Dict[str, ThemePalette] = {
    "dark_cad": ThemePalette(
        id="dark_cad",
        label="深邃蓝黑 (Dark CAD)",
        is_light=False,
        window_bg="#0f141c",
        menubar_bg="#121822",
        chrome_bg="#151c27",
        surface_bg="#121822",
        surface_alt_bg="#161e2b",
        editor_bg="#111822",
        log_bg="#0b0f16",
        canvas_bg="#18202c",
        border="#263244",
        border_strong="#334155",
        divider="#222e40",
        btn_bg="#1e293b",
        btn_hover="#283548",
        btn_pressed="#172030",
        btn_disabled_bg="#141b26",
        btn_disabled_border="#1e293b",
        hover_subtle="#243044",
        text="#e5e9f0",
        text_secondary="#cbd5e1",
        text_muted="#94a3b8",
        text_disabled="#64748b",
        group_title="#93c5fd",
        primary="#2563eb",
        primary_hover="#1d4ed8",
        primary_border="#3b82f6",
        success="#047857",
        success_hover="#065f46",
        success_border="#10b981",
        danger="#dc2626",
        danger_hover="#b91c1c",
        danger_border="#ef4444",
        accent="#7c3aed",
        accent_hover="#6d28d9",
        accent_border="#8b5cf6",
        info_text="#38bdf8",
        banner_bg="#132236",
        banner_border="#2563eb",
        banner_fg="#e0f2fe",
        tip_bg="#132236",
        tip_border="#263d5c",
        tip_fg="#7dd3fc",
        chip_bg="#1e293b",
        chip_fg="#93c5fd",
        chip_border="#334155",
        badge_sel_bg="#161e2b",
        badge_sel_fg="#93c5fd",
        selection_bg="#1d4ed8",
        selection_fg="#ffffff",
        update_badge_bg="#065f46",
        update_badge_fg="#ecfdf5",
        update_badge_border="#10b981",
        badge_ok_bg="#14532d",
        badge_ok_fg="#dcfce7",
        badge_err_bg="#7f1d1d",
        badge_err_fg="#fee2e2",
        badge_run_bg="#1e3a8a",
        badge_run_fg="#dbeafe",
        badge_warn_bg="#713f12",
        badge_warn_fg="#fef3c7",
        badge_skip_bg="#334155",
        badge_skip_fg="#cbd5e1",
        progress_chunk="#1d4ed8",
        sw_ok="#10b981",
        sw_err="#ef4444",
        sw_idle="#94a3b8",
        scroll_handle="#2b384c",
        scroll_handle_hover="#475569",
    ),
    "solidworks_light": ThemePalette(
        id="solidworks_light",
        label="工业浅灰 (CAD Light)",
        is_light=True,
        window_bg="#f1f5f9",
        menubar_bg="#e8edf4",
        chrome_bg="#e8edf4",
        surface_bg="#ffffff",
        surface_alt_bg="#f8fafc",
        editor_bg="#ffffff",
        log_bg="#f8fafc",
        canvas_bg="#e2e8f0",
        border="#cbd5e1",
        border_strong="#94a3b8",
        divider="#e2e8f0",
        btn_bg="#ffffff",
        btn_hover="#e2e8f0",
        btn_pressed="#cbd5e1",
        btn_disabled_bg="#f1f5f9",
        btn_disabled_border="#cbd5e1",
        hover_subtle="#dbe4ee",
        text="#0f172a",
        text_secondary="#334155",
        text_muted="#475569",
        text_disabled="#94a3b8",
        group_title="#1e40af",
        primary="#1d4ed8",
        primary_hover="#1e40af",
        primary_border="#1d4ed8",
        success="#047857",
        success_hover="#065f46",
        success_border="#047857",
        danger="#dc2626",
        danger_hover="#b91c1c",
        danger_border="#dc2626",
        accent="#6d28d9",
        accent_hover="#5b21b6",
        accent_border="#6d28d9",
        info_text="#0369a1",
        banner_bg="#dbeafe",
        banner_border="#3b82f6",
        banner_fg="#0f172a",
        tip_bg="#e0f2fe",
        tip_border="#7dd3fc",
        tip_fg="#0c4a6e",
        chip_bg="#e2e8f0",
        chip_fg="#1e3a8a",
        chip_border="#94a3b8",
        badge_sel_bg="#dbeafe",
        badge_sel_fg="#1e3a8a",
        selection_bg="#1d4ed8",
        selection_fg="#ffffff",
        update_badge_bg="#047857",
        update_badge_fg="#ffffff",
        update_badge_border="#065f46",
        badge_ok_bg="#dcfce7",
        badge_ok_fg="#14532d",
        badge_err_bg="#fee2e2",
        badge_err_fg="#7f1d1d",
        badge_run_bg="#dbeafe",
        badge_run_fg="#1e3a8a",
        badge_warn_bg="#fef3c7",
        badge_warn_fg="#78350f",
        badge_skip_bg="#e2e8f0",
        badge_skip_fg="#334155",
        progress_chunk="#93c5fd",
        sw_ok="#047857",
        sw_err="#b91c1c",
        sw_idle="#64748b",
        scroll_handle="#94a3b8",
        scroll_handle_hover="#64748b",
    ),
    "graphite_pro": ThemePalette(
        id="graphite_pro",
        label="石墨碳灰 (Graphite Pro)",
        is_light=False,
        window_bg="#18181b",
        menubar_bg="#1c1c20",
        chrome_bg="#202024",
        surface_bg="#1c1c20",
        surface_alt_bg="#232328",
        editor_bg="#19191d",
        log_bg="#121215",
        canvas_bg="#242429",
        border="#3f3f46",
        border_strong="#52525b",
        divider="#2e2e34",
        btn_bg="#27272a",
        btn_hover="#323238",
        btn_pressed="#1f1f23",
        btn_disabled_bg="#1c1c20",
        btn_disabled_border="#2e2e34",
        hover_subtle="#323238",
        text="#f4f4f5",
        text_secondary="#d4d4d8",
        text_muted="#a1a1aa",
        text_disabled="#71717a",
        group_title="#93c5fd",
        primary="#2563eb",
        primary_hover="#1d4ed8",
        primary_border="#60a5fa",
        success="#047857",
        success_hover="#065f46",
        success_border="#34d399",
        danger="#dc2626",
        danger_hover="#b91c1c",
        danger_border="#f87171",
        accent="#7c3aed",
        accent_hover="#6d28d9",
        accent_border="#a78bfa",
        info_text="#60a5fa",
        banner_bg="#27272a",
        banner_border="#3b82f6",
        banner_fg="#f4f4f5",
        tip_bg="#232328",
        tip_border="#3f3f46",
        tip_fg="#bfdbfe",
        chip_bg="#27272a",
        chip_fg="#bfdbfe",
        chip_border="#3f3f46",
        badge_sel_bg="#27272a",
        badge_sel_fg="#bfdbfe",
        selection_bg="#2563eb",
        selection_fg="#ffffff",
        update_badge_bg="#065f46",
        update_badge_fg="#ecfdf5",
        update_badge_border="#10b981",
        badge_ok_bg="#14532d",
        badge_ok_fg="#dcfce7",
        badge_err_bg="#7f1d1d",
        badge_err_fg="#fee2e2",
        badge_run_bg="#1e3a8a",
        badge_run_fg="#dbeafe",
        badge_warn_bg="#713f12",
        badge_warn_fg="#fef3c7",
        badge_skip_bg="#3f3f46",
        badge_skip_fg="#d4d4d8",
        progress_chunk="#2563eb",
        sw_ok="#10b981",
        sw_err="#f87171",
        sw_idle="#a1a1aa",
        scroll_handle="#3f3f46",
        scroll_handle_hover="#52525b",
    ),
    "blueprint_slate": ThemePalette(
        id="blueprint_slate",
        label="经典蓝图 (Blueprint Slate)",
        is_light=False,
        window_bg="#0b1929",
        menubar_bg="#0e1f33",
        chrome_bg="#102338",
        surface_bg="#0e1f33",
        surface_alt_bg="#122740",
        editor_bg="#0a1625",
        log_bg="#08121e",
        canvas_bg="#11263d",
        border="#1e3a5f",
        border_strong="#2c5282",
        divider="#18304d",
        btn_bg="#142d49",
        btn_hover="#1d3c60",
        btn_pressed="#0f233a",
        btn_disabled_bg="#0c1b2c",
        btn_disabled_border="#18304d",
        hover_subtle="#1a3554",
        text="#e0f2fe",
        text_secondary="#bae6fd",
        text_muted="#7fa6c7",
        text_disabled="#557796",
        group_title="#7dd3fc",
        primary="#0369a1",
        primary_hover="#075985",
        primary_border="#38bdf8",
        success="#0f766e",
        success_hover="#115e59",
        success_border="#2dd4bf",
        danger="#e11d48",
        danger_hover="#be123c",
        danger_border="#fb7185",
        accent="#4f46e5",
        accent_hover="#4338ca",
        accent_border="#818cf8",
        info_text="#38bdf8",
        banner_bg="#102a45",
        banner_border="#0284c7",
        banner_fg="#e0f2fe",
        tip_bg="#102a45",
        tip_border="#1e4976",
        tip_fg="#7dd3fc",
        chip_bg="#142d49",
        chip_fg="#7dd3fc",
        chip_border="#1e3a5f",
        badge_sel_bg="#142d49",
        badge_sel_fg="#7dd3fc",
        selection_bg="#0369a1",
        selection_fg="#ffffff",
        update_badge_bg="#0f766e",
        update_badge_fg="#f0fdfa",
        update_badge_border="#2dd4bf",
        badge_ok_bg="#134e4a",
        badge_ok_fg="#ccfbf1",
        badge_err_bg="#881337",
        badge_err_fg="#ffe4e6",
        badge_run_bg="#0c4a6e",
        badge_run_fg="#e0f2fe",
        badge_warn_bg="#78350f",
        badge_warn_fg="#fef3c7",
        badge_skip_bg="#1e3a5f",
        badge_skip_fg="#cbd5e1",
        progress_chunk="#0369a1",
        sw_ok="#2dd4bf",
        sw_err="#fb7185",
        sw_idle="#7fa6c7",
        scroll_handle="#1e3a5f",
        scroll_handle_hover="#2c5282",
    ),
}


def get_theme_palette(theme_id: str) -> ThemePalette:
    """Return ThemePalette for theme_id, falling back to 'dark_cad' if unknown/empty."""
    if not theme_id:
        return THEMES["dark_cad"]
    return THEMES.get(theme_id, THEMES["dark_cad"])


def get_theme_qss(theme_id: str) -> str:
    """Build complete PySide6 QSS stylesheet dynamically from ThemePalette."""
    p = get_theme_palette(theme_id)
    muted_danger_hover_bg = "rgba(220, 38, 38, 0.10)" if p.is_light else "rgba(239, 68, 68, 0.16)"
    muted_danger_hover_fg = p.danger if p.is_light else p.danger_border
    soft_accent_bg = "rgba(29, 78, 216, 0.10)" if p.is_light else "rgba(59, 130, 246, 0.16)"
    soft_accent_hover_bg = "rgba(29, 78, 216, 0.18)" if p.is_light else "rgba(59, 130, 246, 0.25)"
    soft_accent_fg = "#1d4ed8" if p.is_light else "#93c5fd"
    preset_active_bg = "rgba(29, 78, 216, 0.12)" if p.is_light else "rgba(59, 130, 246, 0.18)"
    preset_active_fg = "#1e3a8a" if p.is_light else "#dbeafe"
    rail_checked_bg = p.surface_bg if p.is_light else p.btn_bg
    rail_hover_bg = p.surface_alt_bg if p.is_light else p.btn_hover
    global_badge_bg = "rgba(59, 130, 246, 0.12)" if p.is_light else "rgba(59, 130, 246, 0.18)"
    global_badge_fg = "#1d4ed8" if p.is_light else "#93c5fd"
    global_badge_border = "rgba(59, 130, 246, 0.35)"
    slow_warn_fg = "#b45309" if p.is_light else "#fbbf24"
    stage_active_border = p.info_text
    return f"""
QMainWindow, QDialog {{
    background-color: {p.window_bg};
    color: {p.text};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}}

QWidget {{
    color: {p.text};
}}

QScrollArea {{
    background-color: transparent;
    border: none;
}}

QScrollArea > QWidget > QWidget {{
    background-color: transparent;
}}

QWidget#qt_scrollarea_viewport {{
    background-color: transparent;
}}

QScrollArea#settingsScroll,
QScrollArea#settingsScroll > QWidget#qt_scrollarea_viewport,
QWidget#settingsScrollPage {{
    background-color: {p.surface_bg};
}}

QToolTip {{
    background-color: {p.surface_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    border-radius: 4px;
    padding: 4px 6px;
}}

QMenuBar {{
    background-color: {p.menubar_bg};
    color: {p.text_secondary};
    border-bottom: 1px solid {p.border};
    padding: 3px 6px;
    spacing: 3px;
}}

QMenuBar::item {{
    background-color: transparent;
    color: {p.text_secondary};
    padding: 4px 10px;
    border-radius: 4px;
}}

QMenuBar::item:selected {{
    background-color: {p.hover_subtle};
    color: {p.text};
}}

QMenuBar::item:pressed {{
    background-color: {p.btn_pressed};
    color: {p.text};
}}

QMenu {{
    background-color: {p.surface_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    border-radius: 6px;
    padding: 4px 0;
}}

QMenu::item {{
    padding: 6px 24px 6px 14px;
}}

QMenu::item:selected {{
    background-color: {p.primary};
    color: #ffffff;
}}

QMenu::item:disabled {{
    color: {p.text_disabled};
}}

QMenu::separator {{
    height: 1px;
    background-color: {p.border};
    margin: 4px 8px;
}}

QToolBar {{
    background-color: {p.chrome_bg};
    border: none;
    border-bottom: 1px solid {p.border};
    padding: 5px 8px;
    spacing: 6px;
}}

QToolBar#mainToolBar {{
    padding: 3px 4px;
    spacing: 2px;
}}

QToolBar#mainToolBar QToolButton, QToolBar#mainToolBar QPushButton {{
    padding: 3px 4px;
}}

QToolBar#mainToolBar QPushButton[stageActive="true"],
QToolBar#mainToolBar QToolButton[stageActive="true"] {{
    border: 2px solid {stage_active_border};
    padding: 2px 3px;
}}

QToolBar#mainToolBar QToolButton[popupMode="1"] {{
    padding-right: 16px;
}}

QToolBar#mainToolBar QToolButton[popupMode="1"][stageActive="true"] {{
    padding-right: 15px;
}}

QToolBar#mainToolBar QToolButton::menu-button {{
    width: 15px;
}}

QToolBar#mainToolBar QComboBox {{
    padding: 3px 5px;
}}

QToolBar#mainToolBar::separator {{
    width: 1px;
    margin: 4px 1px;
}}

QToolBar::separator {{
    background-color: {p.border};
    width: 1px;
    margin: 4px 4px;
}}

QToolButton, QPushButton {{
    background-color: {p.btn_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    border-radius: 6px;
    padding: 5px 11px;
    font-weight: 500;
}}

QToolButton[popupMode="1"] {{
    padding-right: 24px;
}}

QToolButton::menu-button {{
    border: none;
    border-left: 1px solid {p.border_strong};
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
    width: 20px;
}}

QToolButton::menu-button:hover {{
    background-color: {p.btn_hover};
}}

QToolButton:hover, QPushButton:hover {{
    background-color: {p.btn_hover};
    border-color: {p.primary_border};
}}

QToolButton:pressed, QPushButton:pressed {{
    background-color: {p.btn_pressed};
}}

QToolButton:checked, QPushButton:checked {{
    background-color: {p.hover_subtle};
    border-color: {p.primary_border};
    color: {p.text};
}}

QPushButton:disabled, QToolButton:disabled {{
    background-color: {p.btn_disabled_bg};
    color: {p.text_disabled};
    border-color: {p.btn_disabled_border};
}}

QPushButton#primaryBtn {{
    background-color: {p.primary};
    border-color: {p.primary_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#primaryBtn:hover {{
    background-color: {p.primary_hover};
}}
QPushButton#primaryBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
}}

QPushButton#successBtn {{
    background-color: {p.success};
    border-color: {p.success_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#successBtn:hover {{
    background-color: {p.success_hover};
}}
QPushButton#successBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
}}

QPushButton#dangerBtn {{
    background-color: {p.danger};
    border-color: {p.danger_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#dangerBtn:hover {{
    background-color: {p.danger_hover};
}}
QPushButton#dangerBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
    font-weight: 500;
}}

QPushButton#accentBtn {{
    background-color: {p.accent};
    border-color: {p.accent_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#accentBtn:hover {{
    background-color: {p.accent_hover};
}}

QPushButton#mutedDangerBtn {{
    background-color: {p.btn_bg};
    border-color: {p.border_strong};
    color: {p.text_secondary};
    font-weight: 500;
}}
QPushButton#mutedDangerBtn:hover {{
    background-color: {muted_danger_hover_bg};
    border-color: {p.danger_border};
    color: {muted_danger_hover_fg};
}}
QPushButton#mutedDangerBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
}}

QPushButton#softAccentBtn {{
    background-color: {soft_accent_bg};
    border-color: {p.primary_border};
    color: {soft_accent_fg};
    font-weight: 600;
}}
QPushButton#softAccentBtn:hover {{
    background-color: {soft_accent_hover_bg};
    border-color: {p.primary_border};
    color: {soft_accent_fg};
}}
QPushButton#softAccentBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
    font-weight: 500;
}}

QPushButton[presetBtn="true"] {{
    background-color: {p.btn_bg};
    border-color: {p.border_strong};
    color: {p.text_secondary};
    font-weight: 500;
}}
QPushButton[presetBtn="true"]:hover {{
    background-color: {p.btn_hover};
    border-color: {p.primary_border};
    color: {p.text};
}}
QPushButton[presetBtn="true"][presetActive="true"] {{
    background-color: {preset_active_bg};
    border-color: {p.primary_border};
    color: {preset_active_fg};
    font-weight: 600;
}}

QPushButton#artifactChip {{
    background-color: {p.chip_bg};
    color: {p.chip_fg};
    border: 1px solid {p.chip_border};
    border-radius: 4px;
    padding: 2px 6px;
    font-size: 11px;
    font-weight: 600;
}}
QPushButton#artifactChip:hover {{
    background-color: {p.primary};
    border-color: {p.primary_border};
    color: #ffffff;
}}
QPushButton#artifactChip:disabled {{
    background-color: {p.btn_disabled_bg};
    color: {p.text_disabled};
    border-color: {p.btn_disabled_border};
    font-weight: 400;
}}

QPushButton#statusFlatBtn {{
    background-color: transparent;
    color: {p.text_secondary};
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#statusFlatBtn:hover {{
    background-color: {p.hover_subtle};
    color: {p.text};
}}
QPushButton#statusFlatBtn[swState="ok"] {{
    color: {p.sw_ok};
    font-weight: 600;
}}
QPushButton#statusFlatBtn[swState="err"] {{
    color: {p.sw_err};
    font-weight: 600;
}}
QPushButton#statusFlatBtn[hasUpdate="true"] {{
    background-color: {p.update_badge_bg};
    color: {p.update_badge_fg};
    border: 1px solid {p.update_badge_border};
    font-weight: 700;
}}

QPushButton#viewerToolBtn {{
    padding: 3px 7px;
    font-size: 12px;
}}

QPushButton#logToggleBtn {{
    background-color: transparent;
    border: none;
    color: {p.text_secondary};
    font-weight: 600;
    padding: 2px 6px;
}}
QPushButton#logToggleBtn:hover {{
    background-color: {p.hover_subtle};
    color: {p.text};
    border-radius: 4px;
}}

QCheckBox {{
    spacing: 6px;
    color: {p.text_secondary};
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {p.border_strong};
    border-radius: 3px;
    background-color: {p.editor_bg};
}}
QCheckBox::indicator:checked {{
    background-color: {p.primary};
    border-color: {p.primary_border};
}}
QCheckBox::indicator:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
}}

QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox {{
    background-color: {p.editor_bg};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 5px;
    padding: 5px 8px;
    selection-background-color: {p.selection_bg};
    selection-color: {p.selection_fg};
}}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border-color: {p.primary_border};
}}

QSpinBox {{
    padding-right: 22px;
}}

QSpinBox::up-button, QSpinBox::down-button {{
    subcontrol-origin: border;
    width: 20px;
    background-color: {p.btn_bg};
    border-left: 1px solid {p.border_strong};
}}

QSpinBox::up-button {{
    subcontrol-position: top right;
    top: 1px;
    right: 1px;
    border-top-right-radius: 4px;
    border-bottom: 1px solid {p.border};
}}

QSpinBox::down-button {{
    subcontrol-position: bottom right;
    bottom: 1px;
    right: 1px;
    border-bottom-right-radius: 4px;
}}

QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
    background-color: {p.btn_hover};
    border-left-color: {p.primary_border};
}}

QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {{
    background-color: {p.btn_pressed};
}}

QSpinBox::up-button:disabled, QSpinBox::down-button:disabled {{
    background-color: {p.btn_disabled_bg};
    border-left-color: {p.btn_disabled_border};
}}

QSpinBox::up-arrow, QSpinBox::down-arrow {{
    background: transparent;
    image: none;
    width: 0;
    height: 0;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
}}

QSpinBox::up-arrow {{
    border-bottom: 5px solid {p.text_secondary};
}}

QSpinBox::down-arrow {{
    border-top: 5px solid {p.text_secondary};
}}

QSpinBox::up-arrow:hover {{
    border-bottom-color: {p.text};
}}

QSpinBox::down-arrow:hover {{
    border-top-color: {p.text};
}}

QSpinBox::up-arrow:disabled, QSpinBox::up-arrow:off {{
    border-bottom-color: {p.text_disabled};
}}

QSpinBox::down-arrow:disabled, QSpinBox::down-arrow:off {{
    border-top-color: {p.text_disabled};
}}

QComboBox QAbstractItemView {{
    background-color: {p.surface_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    selection-background-color: {p.primary};
    selection-color: #ffffff;
    outline: 0;
}}

QPlainTextEdit#codeEditor {{
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 12px;
    line-height: 1.4;
}}

QPlainTextEdit#logBox {{
    font-family: "Consolas", "Microsoft YaHei UI", monospace;
    font-size: 12px;
    background-color: {p.log_bg};
    border: 1px solid {p.border};
}}

QTableWidget, QTreeWidget {{
    background-color: {p.surface_bg};
    alternate-background-color: {p.surface_alt_bg};
    gridline-color: {p.divider};
    border: 1px solid {p.border};
    border-radius: 6px;
    color: {p.text};
    selection-background-color: {p.selection_bg};
    selection-color: {p.selection_fg};
}}

QTableWidget::item, QTreeWidget::item {{
    border-bottom: 1px solid {p.divider};
}}

QTableWidget::item:selected, QTreeWidget::item:selected {{
    background-color: {p.selection_bg};
    color: {p.selection_fg};
}}

QHeaderView::section {{
    background-color: {p.chrome_bg};
    color: {p.text_secondary};
    border: none;
    border-right: 1px solid {p.border};
    border-bottom: 1px solid {p.border};
    padding: 6px;
    font-weight: 600;
}}

QTabWidget::pane {{
    border: 1px solid {p.border};
    border-radius: 6px;
    background-color: {p.surface_bg};
    top: -1px;
}}

QTabBar::tab {{
    background-color: {p.chrome_bg};
    color: {p.text_muted};
    border: 1px solid {p.border};
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 7px 14px;
    margin-right: 2px;
}}

QTabBar::tab:hover {{
    background-color: {p.hover_subtle};
    color: {p.text};
}}

QTabBar::tab:selected {{
    background-color: {p.surface_bg};
    color: {p.text};
    border-bottom: 2px solid {p.primary_border};
    font-weight: 600;
}}

QGroupBox {{
    border: 1px solid {p.border};
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 10px;
    font-weight: 600;
    color: {p.group_title};
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 5px;
}}

QSplitter::handle {{
    background-color: {p.border};
}}
QSplitter::handle:hover {{
    background-color: {p.primary_border};
}}

QScrollBar:vertical {{
    background-color: {p.window_bg};
    width: 10px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background-color: {p.scroll_handle};
    border-radius: 5px;
    min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{
    background-color: {p.scroll_handle_hover};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}

QScrollBar:horizontal {{
    background-color: {p.window_bg};
    height: 10px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background-color: {p.scroll_handle};
    border-radius: 5px;
    min-width: 24px;
}}
QScrollBar::handle:horizontal:hover {{
    background-color: {p.scroll_handle_hover};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}

QStatusBar {{
    background-color: {p.chrome_bg};
    border-top: 1px solid {p.border};
    color: {p.text_secondary};
}}

QProgressBar {{
    background-color: {p.btn_bg};
    border: 1px solid {p.border_strong};
    border-radius: 4px;
    text-align: center;
    color: {p.text};
    height: 16px;
}}

QProgressBar::chunk {{
    background-color: {p.progress_chunk};
    border-radius: 3px;
}}

QGraphicsView#viewportCanvas {{
    background-color: {p.canvas_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QLabel#selectionBadge {{
    background-color: {p.badge_sel_bg};
    color: {p.badge_sel_fg};
    border: 1px solid {p.border};
    border-radius: 4px;
    padding: 2px 7px;
    font-size: 12px;
    font-weight: 600;
}}

QLabel#sectionCaption {{
    color: {p.text_muted};
    font-size: 11px;
    padding-left: 2px;
}}

QLabel#mutedLabel {{
    color: {p.text_muted};
    font-size: 12px;
}}

QLabel#summaryLabel {{
    color: {p.text};
    font-size: 12px;
}}

QLabel#activityLabel {{
    color: {p.text_muted};
    font-weight: 500;
    padding: 0 8px;
}}

QLabel#activityLabel[running="true"] {{
    color: {p.info_text};
    font-weight: 700;
}}

QLabel#activityLabel[slow="true"] {{
    color: {slow_warn_fg};
    font-weight: 700;
}}

QLabel#bridgeStatus {{
    color: {p.info_text};
    margin-left: 8px;
    font-weight: 500;
}}

QLabel#infoBanner {{
    background-color: {p.banner_bg};
    color: {p.banner_fg};
    padding: 10px;
    border-radius: 6px;
    border: 1px solid {p.banner_border};
}}

QLabel#tipBanner {{
    background-color: {p.tip_bg};
    color: {p.tip_fg};
    font-size: 12px;
    padding: 6px 8px;
    border-radius: 5px;
    border: 1px solid {p.tip_border};
}}

QWidget#updateHeader {{
    background-color: {p.banner_bg};
    border: 1px solid {p.banner_border};
    border-radius: 8px;
}}

QLabel#updateTitle {{
    color: {p.info_text};
    font-size: 15px;
    font-weight: 700;
}}

QFrame#workspaceBanner[mode="package"] {{
    background-color: {p.badge_ok_bg};
    border: 1px solid {p.border};
    border-left: 4px solid {p.success_border};
    border-radius: 6px;
}}

QFrame#workspaceBanner[mode="package"] QLabel#bannerTitle {{
    color: {p.badge_ok_fg};
    font-size: 13px;
    font-weight: 700;
    background-color: transparent;
}}

QFrame#workspaceBanner[mode="package"] QLabel#bannerDesc {{
    color: {p.badge_ok_fg};
    font-size: 12px;
    background-color: transparent;
}}

QFrame#workspaceBanner[mode="folder"] {{
    background-color: {p.surface_alt_bg};
    border: 1px solid {p.border};
    border-left: 4px solid {p.primary_border};
    border-radius: 6px;
}}

QFrame#workspaceBanner[mode="folder"] QLabel#bannerTitle {{
    color: {p.text};
    font-size: 13px;
    font-weight: 700;
    background-color: transparent;
}}

QFrame#workspaceBanner[mode="folder"] QLabel#bannerDesc {{
    color: {p.text_secondary};
    font-size: 12px;
    background-color: transparent;
}}

QLabel#modePill[mode="package"], QFrame#workspaceBanner QLabel#modePill[mode="package"] {{
    background-color: {p.success};
    color: #ffffff;
    border: 1px solid {p.success_border};
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}}

QLabel#modePill[mode="folder"], QFrame#workspaceBanner QLabel#modePill[mode="folder"] {{
    background-color: {p.badge_warn_bg};
    color: {p.badge_warn_fg};
    border: 1px solid {p.border_strong};
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}}

QFrame#projectCard {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QLabel#projectCardTitle {{
    color: {p.text};
    font-size: 13px;
    font-weight: 700;
    background-color: transparent;
}}

QTreeWidget#projectTree {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
    color: {p.text};
    outline: 0;
    padding: 3px;
}}

QTreeWidget#projectTree::item {{
    padding: 4px 6px;
    border-radius: 4px;
}}

QTreeWidget#projectTree::item:hover {{
    background-color: {p.hover_subtle};
    color: {p.text};
}}

QTreeWidget#projectTree::item:selected {{
    background-color: {p.selection_bg};
    color: {p.selection_fg};
}}

QTreeWidget#projectTree::branch {{
    background-color: transparent;
}}

QTreeWidget#projectTree::branch:selected {{
    background-color: transparent;
}}

QFrame#wizardCard {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border_strong};
    border-radius: 8px;
}}

QFrame#wizardCardPrimary {{
    background-color: {p.surface_alt_bg};
    border: 2px solid {p.primary_border};
    border-radius: 8px;
}}

QFrame#wizardSessionStrip {{
    background-color: {p.banner_bg};
    border: 1px solid {p.banner_border};
    border-radius: 6px;
}}

QFrame#wizardSessionStrip QLabel {{
    color: {p.banner_fg};
    background-color: transparent;
}}

QLabel#wizardTitle {{
    color: {p.text};
    font-size: 16px;
    font-weight: 700;
    background-color: transparent;
}}

QLabel#wizardCardTitle {{
    color: {p.text};
    font-size: 14px;
    font-weight: 700;
    background-color: transparent;
}}

QLabel#wizardCardBody {{
    color: {p.text_secondary};
    font-size: 12px;
    background-color: transparent;
}}

QLabel#storageHintLabel {{
    color: {p.text_muted};
    font-size: 11px;
    background-color: transparent;
}}

QListWidget#recentPackageList {{
    background-color: {p.editor_bg};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 5px;
    outline: 0;
    padding: 2px;
}}

QListWidget#recentPackageList::item {{
    padding: 5px 8px;
    border-radius: 4px;
}}

QListWidget#recentPackageList::item:hover {{
    background-color: {p.hover_subtle};
}}

QListWidget#recentPackageList::item:selected {{
    background-color: {p.selection_bg};
    color: {p.selection_fg};
}}

QTabWidget#centerTabs > QTabBar::tab {{
    padding: 5px 10px;
    margin-right: 2px;
}}

QToolButton#newProjectTabBtn::menu-indicator {{
    subcontrol-position: right center;
    padding-right: 4px;
}}

QTabWidget#workspaceTabs::pane {{
    border: none;
    border-top: 1px solid {p.border};
    border-radius: 0px;
    background-color: {p.window_bg};
    top: 0px;
}}

QTabWidget#workspaceTabs::tab-bar {{
    left: 8px;
}}

QTabWidget#workspaceTabs > QTabBar::tab {{
    background-color: transparent;
    color: {p.text_muted};
    border: none;
    border-bottom: 2px solid transparent;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
    padding: 5px 14px;
    margin-right: 6px;
    font-weight: 500;
}}

QTabWidget#workspaceTabs > QTabBar::tab:hover {{
    background-color: {p.hover_subtle};
    color: {p.text};
}}

QTabWidget#workspaceTabs > QTabBar::tab:selected {{
    background-color: transparent;
    color: {p.text};
    border-bottom: 2px solid {p.primary_border};
    font-weight: 600;
}}

QFrame#quoteSyncBar {{
    background-color: {p.banner_bg};
    border: none;
    border-bottom: 1px solid {p.banner_border};
}}

QFrame#quoteSyncBar QLabel#quoteSyncStatus {{
    color: {p.banner_fg};
    font-size: 12px;
    font-weight: 600;
    background-color: transparent;
}}

QFrame#compactSummaryBar {{
    background-color: {p.surface_alt_bg};
    border: none;
    border-bottom: 1px solid {p.border};
}}

QFrame#activityRail {{
    background-color: {p.menubar_bg};
    border-right: 1px solid {p.border};
}}

QLabel#railSectionCaption {{
    color: {p.text_muted};
    font-size: 10px;
    font-weight: 600;
    padding: 2px 0px 0px 0px;
}}

QToolButton#railBtn {{
    background-color: transparent;
    color: {p.text_secondary};
    border: none;
    border-left: 2px solid transparent;
    border-radius: 0px;
    padding: 6px 2px;
    font-size: 11px;
    font-weight: 500;
}}
QToolButton#railBtn:hover {{
    background-color: {rail_hover_bg};
    color: {p.text};
}}
QToolButton#railBtn:checked {{
    background-color: {rail_checked_bg};
    color: {p.text};
    border-left: 2px solid #3b82f6;
    font-weight: 600;
}}

QLabel#globalScopeBadge {{
    background-color: {global_badge_bg};
    color: {global_badge_fg};
    border: 1px solid {global_badge_border};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QToolButton#allProjectsBtn {{
    background-color: {p.btn_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    border-radius: 5px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QToolButton#allProjectsBtn:hover {{
    background-color: {p.btn_hover};
    border-color: {p.primary_border};
}}
"""


DARK_CAD_QSS: str = get_theme_qss("dark_cad")
