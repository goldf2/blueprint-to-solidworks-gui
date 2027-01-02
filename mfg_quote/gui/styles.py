"""Multi-theme industrial CAD stylesheet system for PySide6 matching bp2sw visual identity."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import tempfile
from typing import Dict, Tuple

logger = logging.getLogger(__name__)

_CHECK_WHITE_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
    "<path d='M3.2 8.4l3 3 6.6-6.8' fill='none' stroke='#ffffff' "
    "stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)


def _ensure_ui_svg_path(filename: str, svg_markup: str) -> str:
    """Materialize a small local SVG asset for crisp QSS rendering across Qt backends."""
    asset_path = Path(tempfile.gettempdir()) / "mfg_quote_ui_assets" / filename
    try:
        if not asset_path.is_file() or asset_path.read_text(encoding="utf-8") != svg_markup:
            asset_path.parent.mkdir(parents=True, exist_ok=True)
            asset_path.write_text(svg_markup, encoding="utf-8")
        return asset_path.as_posix()
    except OSError as exc:
        logger.warning("Failed to materialize UI SVG asset %s: %s", filename, exc)
        return ""


def _ensure_checkmark_svg_path() -> str:
    """Return a local SVG path for crisp QSS checkbox checkmarks across Qt backends."""
    return _ensure_ui_svg_path("check_white.svg", _CHECK_WHITE_SVG)


def _ensure_chevron_svg_path(direction: str, color: str) -> str:
    """Return a local SVG path for crisp spinbox up/down chevron arrows keyed by color."""
    if direction == "up":
        path_d = "M2 6.8L5 3.4L8 6.8"
    elif direction == "down":
        path_d = "M2 3.2L5 6.6L8 3.2"
    else:
        raise ValueError(f"Unsupported chevron direction: {direction!r}")
    color_slug = "".join(ch for ch in color.lower() if ch.isalnum()) or "default"
    svg_markup = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'>"
        f"<path d='{path_d}' fill='none' stroke='{color}' "
        "stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round'/>"
        "</svg>"
    )
    return _ensure_ui_svg_path(f"chevron_{direction}_{color_slug}.svg", svg_markup)


def _qss_image_rule(svg_path: str) -> str:
    return f'image: url("{svg_path}");' if svg_path else "image: none;"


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

    # KPI & data-table semantic foregrounds
    kpi_accent_fg: str
    kpi_success_fg: str
    kpi_warn_fg: str
    kpi_danger_fg: str
    critical_stage_fg: str

    # Banners & semantic chips
    banner_bg: str
    banner_border: str
    banner_fg: str
    chip_bg: str
    chip_fg: str
    chip_border: str
    selection_bg: str
    selection_fg: str

    # Table & review status badges (bg, fg, border)
    badge_ok_bg: str
    badge_ok_fg: str
    badge_ok_border: str
    badge_err_bg: str
    badge_err_fg: str
    badge_err_border: str
    badge_run_bg: str
    badge_run_fg: str
    badge_run_border: str
    badge_warn_bg: str
    badge_warn_fg: str
    badge_warn_border: str
    badge_pending_bg: str
    badge_pending_fg: str
    badge_pending_border: str
    badge_adjusted_bg: str
    badge_adjusted_fg: str
    badge_adjusted_border: str

    # Process step row tints (subcontract heat/surface treatment)
    subcontract_ht_bg: str
    subcontract_sf_bg: str

    # Matplotlib canvas colors
    chart_fig_bg: str
    chart_ax_bg: str
    chart_grid: str

    # Progress & scrollbars
    progress_chunk: str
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
        kpi_accent_fg="#60a5fa",
        kpi_success_fg="#34d399",
        kpi_warn_fg="#fbbf24",
        kpi_danger_fg="#f87171",
        critical_stage_fg="#fb923c",
        banner_bg="#132236",
        banner_border="#2563eb",
        banner_fg="#e0f2fe",
        chip_bg="#1e293b",
        chip_fg="#93c5fd",
        chip_border="#334155",
        selection_bg="#1d4ed8",
        selection_fg="#ffffff",
        badge_ok_bg="#14532d",
        badge_ok_fg="#dcfce7",
        badge_ok_border="#10b981",
        badge_err_bg="#7f1d1d",
        badge_err_fg="#fee2e2",
        badge_err_border="#ef4444",
        badge_run_bg="#1e3a8a",
        badge_run_fg="#dbeafe",
        badge_run_border="#3b82f6",
        badge_warn_bg="#713f12",
        badge_warn_fg="#fef3c7",
        badge_warn_border="#f59e0b",
        badge_pending_bg="#1e3a5f",
        badge_pending_fg="#93c5fd",
        badge_pending_border="#2563eb",
        badge_adjusted_bg="#4c1d95",
        badge_adjusted_fg="#ddd6fe",
        badge_adjusted_border="#8b5cf6",
        subcontract_ht_bg="#3b2f0b",
        subcontract_sf_bg="#0f2c3f",
        chart_fig_bg="#121822",
        chart_ax_bg="#0f151e",
        chart_grid="#263244",
        progress_chunk="#1d4ed8",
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
        kpi_accent_fg="#1d4ed8",
        kpi_success_fg="#047857",
        kpi_warn_fg="#b45309",
        kpi_danger_fg="#dc2626",
        critical_stage_fg="#c2410c",
        banner_bg="#dbeafe",
        banner_border="#3b82f6",
        banner_fg="#0f172a",
        chip_bg="#e2e8f0",
        chip_fg="#1e3a8a",
        chip_border="#94a3b8",
        selection_bg="#1d4ed8",
        selection_fg="#ffffff",
        badge_ok_bg="#dcfce7",
        badge_ok_fg="#14532d",
        badge_ok_border="#16a34a",
        badge_err_bg="#fee2e2",
        badge_err_fg="#7f1d1d",
        badge_err_border="#dc2626",
        badge_run_bg="#dbeafe",
        badge_run_fg="#1e3a8a",
        badge_run_border="#2563eb",
        badge_warn_bg="#fef3c7",
        badge_warn_fg="#78350f",
        badge_warn_border="#d97706",
        badge_pending_bg="#e2e8f0",
        badge_pending_fg="#334155",
        badge_pending_border="#94a3b8",
        badge_adjusted_bg="#ede9fe",
        badge_adjusted_fg="#5b21b6",
        badge_adjusted_border="#7c3aed",
        subcontract_ht_bg="#fef3c7",
        subcontract_sf_bg="#e0f2fe",
        chart_fig_bg="#ffffff",
        chart_ax_bg="#f8fafc",
        chart_grid="#cbd5e1",
        progress_chunk="#2563eb",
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
        kpi_accent_fg="#60a5fa",
        kpi_success_fg="#34d399",
        kpi_warn_fg="#fbbf24",
        kpi_danger_fg="#f87171",
        critical_stage_fg="#fb923c",
        banner_bg="#27272a",
        banner_border="#3b82f6",
        banner_fg="#f4f4f5",
        chip_bg="#27272a",
        chip_fg="#bfdbfe",
        chip_border="#3f3f46",
        selection_bg="#2563eb",
        selection_fg="#ffffff",
        badge_ok_bg="#14532d",
        badge_ok_fg="#dcfce7",
        badge_ok_border="#10b981",
        badge_err_bg="#7f1d1d",
        badge_err_fg="#fee2e2",
        badge_err_border="#ef4444",
        badge_run_bg="#1e3a8a",
        badge_run_fg="#dbeafe",
        badge_run_border="#60a5fa",
        badge_warn_bg="#713f12",
        badge_warn_fg="#fef3c7",
        badge_warn_border="#f59e0b",
        badge_pending_bg="#27272a",
        badge_pending_fg="#bfdbfe",
        badge_pending_border="#52525b",
        badge_adjusted_bg="#4c1d95",
        badge_adjusted_fg="#ddd6fe",
        badge_adjusted_border="#a78bfa",
        subcontract_ht_bg="#3f3112",
        subcontract_sf_bg="#162d3d",
        chart_fig_bg="#1c1c20",
        chart_ax_bg="#16161a",
        chart_grid="#3f3f46",
        progress_chunk="#2563eb",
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
        kpi_accent_fg="#38bdf8",
        kpi_success_fg="#2dd4bf",
        kpi_warn_fg="#fbbf24",
        kpi_danger_fg="#fb7185",
        critical_stage_fg="#fb923c",
        banner_bg="#102a45",
        banner_border="#0284c7",
        banner_fg="#e0f2fe",
        chip_bg="#142d49",
        chip_fg="#7dd3fc",
        chip_border="#1e3a5f",
        selection_bg="#0369a1",
        selection_fg="#ffffff",
        badge_ok_bg="#134e4a",
        badge_ok_fg="#ccfbf1",
        badge_ok_border="#2dd4bf",
        badge_err_bg="#881337",
        badge_err_fg="#ffe4e6",
        badge_err_border="#fb7185",
        badge_run_bg="#0c4a6e",
        badge_run_fg="#e0f2fe",
        badge_run_border="#38bdf8",
        badge_warn_bg="#78350f",
        badge_warn_fg="#fef3c7",
        badge_warn_border="#f59e0b",
        badge_pending_bg="#142d49",
        badge_pending_fg="#7dd3fc",
        badge_pending_border="#2c5282",
        badge_adjusted_bg="#312e81",
        badge_adjusted_fg="#e0e7ff",
        badge_adjusted_border="#818cf8",
        subcontract_ht_bg="#2d2810",
        subcontract_sf_bg="#0f334a",
        chart_fig_bg="#0e1f33",
        chart_ax_bg="#0a1625",
        chart_grid="#1e3a5f",
        progress_chunk="#0369a1",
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
    check_svg_url = _ensure_checkmark_svg_path()
    check_img_rule = f'\n    image: url("{check_svg_url}");' if check_svg_url else ""
    spin_up_img = _qss_image_rule(_ensure_chevron_svg_path("up", p.text_secondary))
    spin_down_img = _qss_image_rule(_ensure_chevron_svg_path("down", p.text_secondary))
    spin_up_hover_img = _qss_image_rule(_ensure_chevron_svg_path("up", p.text))
    spin_down_hover_img = _qss_image_rule(_ensure_chevron_svg_path("down", p.text))
    spin_up_disabled_img = _qss_image_rule(_ensure_chevron_svg_path("up", p.text_disabled))
    spin_down_disabled_img = _qss_image_rule(_ensure_chevron_svg_path("down", p.text_disabled))
    if p.is_light:
        chk_bg = "#ffffff"
        chk_border = "#64748b"
        chk_hover_border = p.primary
        chk_checked_bg = p.primary
        chk_checked_border = p.primary_hover
        chk_checked_hover_bg = p.primary_hover
    else:
        chk_bg = p.btn_bg
        chk_border = "#64748b"
        chk_hover_border = "#94a3b8"
        chk_checked_bg = "#3b82f6"
        chk_checked_border = "#60a5fa"
        chk_checked_hover_bg = "#2563eb"
    muted_danger_hover_bg = "rgba(220, 38, 38, 0.10)" if p.is_light else "rgba(239, 68, 68, 0.16)"
    muted_danger_hover_fg = p.danger if p.is_light else p.danger_border
    soft_accent_bg = "rgba(29, 78, 216, 0.10)" if p.is_light else "rgba(59, 130, 246, 0.16)"
    soft_accent_hover_bg = "rgba(29, 78, 216, 0.18)" if p.is_light else "rgba(59, 130, 246, 0.25)"
    soft_accent_fg = "#1d4ed8" if p.is_light else "#93c5fd"
    preset_active_bg = "rgba(29, 78, 216, 0.12)" if p.is_light else "rgba(59, 130, 246, 0.18)"
    preset_active_fg = "#1e3a8a" if p.is_light else "#dbeafe"
    success_btn_bg = "#0f766e" if p.is_light else "#166558"
    success_btn_hover = "#0d5f59" if p.is_light else "#115247"
    success_btn_border = "#0f766e" if p.is_light else "#1f7a6b"
    accent_btn_bg = "#334155" if p.is_light else "#3f4f78"
    accent_btn_hover = "#1e293b" if p.is_light else "#344266"
    accent_btn_border = "#475569" if p.is_light else "#516494"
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
    border-bottom: 1px solid {p.divider};
    padding: 2px 6px;
    spacing: 2px;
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

QPushButton[compact="true"], QToolButton[compact="true"] {{
    padding: 4px 7px;
    font-size: 12px;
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

QPushButton:disabled, QToolButton:disabled {{
    background-color: {p.btn_disabled_bg};
    color: {p.text_disabled};
    border-color: {p.btn_disabled_border};
}}

QPushButton#primaryBtn, QToolButton#primaryBtn {{
    background-color: {p.primary};
    border-color: {p.primary_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#primaryBtn:hover, QToolButton#primaryBtn:hover {{
    background-color: {p.primary_hover};
}}
QPushButton#primaryBtn:disabled, QToolButton#primaryBtn:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
    color: {p.text_disabled};
}}

QPushButton#successBtn, QToolButton#successBtn {{
    background-color: {success_btn_bg};
    border-color: {success_btn_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#successBtn:hover, QToolButton#successBtn:hover {{
    background-color: {success_btn_hover};
}}
QToolButton#successBtn::menu-button {{
    border-left: 1px solid {success_btn_border};
}}
QToolButton#successBtn::menu-button:hover {{
    background-color: {success_btn_hover};
}}
QPushButton#successBtn:disabled, QToolButton#successBtn:disabled {{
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

QPushButton#accentBtn, QToolButton#accentBtn {{
    background-color: {accent_btn_bg};
    border-color: {accent_btn_border};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#accentBtn:hover, QToolButton#accentBtn:hover {{
    background-color: {accent_btn_hover};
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
    padding: 2px 8px;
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

QPushButton#stepEquipThumbBtn {{
    background-color: {p.canvas_bg};
    border: 1px solid {p.border_strong};
    border-radius: 4px;
    padding: 2px;
    color: {p.text_muted};
    font-size: 11px;
}}
QPushButton#stepEquipThumbBtn:hover:enabled {{
    border-color: {p.primary_border};
}}

QCheckBox {{
    spacing: 6px;
    color: {p.text_secondary};
}}
QCheckBox::indicator,
QTableWidget::indicator,
QTableView::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {chk_border};
    border-radius: 3px;
    background-color: {chk_bg};
}}
QCheckBox::indicator:hover,
QTableWidget::indicator:hover,
QTableView::indicator:hover {{
    border-color: {chk_hover_border};
}}
QCheckBox::indicator:checked,
QTableWidget::indicator:checked,
QTableView::indicator:checked {{
    background-color: {chk_checked_bg};
    border-color: {chk_checked_border};{check_img_rule}
}}
QCheckBox::indicator:checked:hover,
QTableWidget::indicator:checked:hover,
QTableView::indicator:checked:hover {{
    background-color: {chk_checked_hover_bg};
    border-color: {chk_checked_border};{check_img_rule}
}}
QCheckBox::indicator:disabled,
QTableWidget::indicator:disabled,
QTableView::indicator:disabled {{
    background-color: {p.btn_disabled_bg};
    border-color: {p.btn_disabled_border};
}}
QCheckBox::indicator:checked:disabled,
QTableWidget::indicator:checked:disabled,
QTableView::indicator:checked:disabled {{
    background-color: {p.border_strong};
    border-color: {p.btn_disabled_border};{check_img_rule}
}}

QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {p.editor_bg};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 5px;
    padding: 4px 8px;
    selection-background-color: {p.selection_bg};
    selection-color: {p.selection_fg};
}}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {p.primary_border};
}}

QSpinBox, QDoubleSpinBox {{
    padding-right: 22px;
}}

QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    width: 20px;
    background-color: {p.btn_bg};
    border-left: 1px solid {p.border_strong};
}}

QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-position: top right;
    top: 1px;
    right: 1px;
    border-top-right-radius: 4px;
    border-bottom: 1px solid {p.border};
}}

QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-position: bottom right;
    bottom: 1px;
    right: 1px;
    border-bottom-right-radius: 4px;
}}

QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
    background-color: {p.btn_hover};
    border-left-color: {p.primary_border};
}}

QSpinBox::up-button:pressed, QSpinBox::down-button:pressed,
QDoubleSpinBox::up-button:pressed, QDoubleSpinBox::down-button:pressed {{
    background-color: {p.btn_pressed};
}}

QSpinBox::up-button:disabled, QSpinBox::down-button:disabled,
QDoubleSpinBox::up-button:disabled, QDoubleSpinBox::down-button:disabled {{
    background-color: {p.btn_disabled_bg};
    border-left-color: {p.btn_disabled_border};
}}

QSpinBox::up-arrow, QSpinBox::down-arrow,
QDoubleSpinBox::up-arrow, QDoubleSpinBox::down-arrow {{
    background: transparent;
    border: none;
    width: 10px;
    height: 10px;
}}

QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    {spin_up_img}
}}

QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    {spin_down_img}
}}

QSpinBox::up-arrow:hover, QDoubleSpinBox::up-arrow:hover {{
    {spin_up_hover_img}
}}

QSpinBox::down-arrow:hover, QDoubleSpinBox::down-arrow:hover {{
    {spin_down_hover_img}
}}

QSpinBox::up-arrow:disabled, QSpinBox::up-arrow:off,
QDoubleSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:off {{
    {spin_up_disabled_img}
}}

QSpinBox::down-arrow:disabled, QSpinBox::down-arrow:off,
QDoubleSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:off {{
    {spin_down_disabled_img}
}}

QSpinBox[inTable="true"], QDoubleSpinBox[inTable="true"] {{
    border: 1px solid {p.border};
    padding: 1px 4px;
    padding-right: 4px;
}}

QSpinBox[inTable="true"]:focus, QDoubleSpinBox[inTable="true"]:focus {{
    border-color: {p.primary_border};
}}

QSpinBox[inTable="true"]::up-button, QSpinBox[inTable="true"]::down-button,
QDoubleSpinBox[inTable="true"]::up-button, QDoubleSpinBox[inTable="true"]::down-button {{
    width: 0;
    border: none;
}}

QSpinBox[inTable="true"]::up-arrow, QSpinBox[inTable="true"]::down-arrow,
QDoubleSpinBox[inTable="true"]::up-arrow, QDoubleSpinBox[inTable="true"]::down-arrow {{
    image: none;
    width: 0;
    height: 0;
}}

QComboBox QAbstractItemView {{
    background-color: {p.surface_bg};
    color: {p.text};
    border: 1px solid {p.border_strong};
    selection-background-color: {p.primary};
    selection-color: #ffffff;
    outline: 0;
}}

QTableWidget, QTableView, QTreeWidget {{
    background-color: {p.surface_bg};
    alternate-background-color: {p.surface_alt_bg};
    gridline-color: {p.divider};
    border: 1px solid {p.border};
    border-radius: 6px;
    color: {p.text};
    selection-background-color: {p.selection_bg};
    selection-color: {p.selection_fg};
}}

QTableWidget::item, QTableView::item, QTreeWidget::item {{
    border-bottom: 1px solid {p.divider};
}}

QTableWidget::item:selected, QTableView::item:selected, QTreeWidget::item:selected {{
    background-color: {p.selection_bg};
    color: {p.selection_fg};
}}

QHeaderView {{
    background-color: {p.surface_bg};
    color: {p.text_secondary};
    border: none;
}}

QHeaderView:horizontal {{
    background-color: {p.chrome_bg};
}}

QHeaderView:vertical {{
    background-color: {p.surface_bg};
}}

QHeaderView::section {{
    background-color: {p.chrome_bg};
    color: {p.text_secondary};
    border: none;
    border-right: 1px solid {p.border};
    border-bottom: 1px solid {p.border};
    padding: 5px 6px;
    font-weight: 600;
}}

QTableCornerButton::section {{
    background-color: {p.chrome_bg};
    border: none;
    border-right: 1px solid {p.border};
    border-bottom: 1px solid {p.border};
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
    background-color: {p.surface_bg};
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 5px;
}}

QFrame#kpiCard {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 7px;
}}

QFrame#inspectorPanel {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QFrame#summaryCard, QFrame#stepEquipStrip {{
    background-color: {p.surface_alt_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QFrame#compactSummaryBar {{
    background-color: {p.surface_alt_bg};
    border: none;
    border-bottom: 1px solid {p.border};
}}

QWidget#logDrawer {{
    background-color: {p.chrome_bg};
    border-top: 1px solid {p.border};
}}

QPlainTextEdit#logView {{
    font-family: "Consolas", "Cascadia Code", "Microsoft YaHei UI", monospace;
    font-size: 12px;
    background-color: {p.log_bg};
    color: {p.text_secondary};
    border: 1px solid {p.border};
    border-radius: 5px;
}}

QGraphicsView#viewportCanvas {{
    background-color: {p.canvas_bg};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QLabel#kpiTitle {{
    color: {p.text_muted};
    font-size: 11px;
    font-weight: 600;
}}

QLabel#kpiValue {{
    color: {p.text};
    font-size: 16px;
    font-weight: 700;
}}

QLabel#kpiValueAccent {{
    color: {p.kpi_accent_fg};
    font-size: 16px;
    font-weight: 700;
}}

QLabel#kpiValueWarn {{
    color: {p.kpi_warn_fg};
    font-size: 16px;
    font-weight: 700;
}}

QLabel#kpiValueSuccess {{
    color: {p.kpi_success_fg};
    font-size: 16px;
    font-weight: 700;
}}

QLabel#kpiSub {{
    color: {p.text_muted};
    font-size: 11px;
}}

QLabel#panelTitle {{
    color: {p.group_title};
    font-size: 13px;
    font-weight: 700;
}}

QLabel#sectionHint, QLabel#mutedLabel {{
    color: {p.text_muted};
    font-size: 12px;
}}

QLabel#accentLabel {{
    color: {p.kpi_accent_fg};
    font-size: 12px;
    font-weight: 600;
}}

QLabel#warnLabel {{
    color: {p.kpi_warn_fg};
    font-size: 12px;
    font-weight: 700;
}}

QLabel#metaCard {{
    background-color: {p.surface_alt_bg};
    color: {p.text_secondary};
    border: 1px solid {p.border};
    border-radius: 6px;
    padding: 7px;
    font-size: 12px;
}}

QLabel#equipPreviewFrame {{
    background-color: {p.canvas_bg};
    color: {p.text_muted};
    border: 1px solid {p.border};
    border-radius: 6px;
}}

QLabel#badgeAuto, QLabel#badgePending {{
    background-color: {p.badge_pending_bg};
    color: {p.badge_pending_fg};
    border: 1px solid {p.badge_pending_border};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QLabel#badgeReviewed {{
    background-color: {p.badge_ok_bg};
    color: {p.badge_ok_fg};
    border: 1px solid {p.badge_ok_border};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QLabel#badgeCustom, QLabel#badgeAdjusted {{
    background-color: {p.badge_adjusted_bg};
    color: {p.badge_adjusted_fg};
    border: 1px solid {p.badge_adjusted_border};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}}

QLabel#badgeFlagged {{
    background-color: {p.badge_warn_bg};
    color: {p.badge_warn_fg};
    border: 1px solid {p.badge_warn_border};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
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
"""


DARK_CAD_QSS: str = get_theme_qss("dark_cad")
