"""Theme-aware monochrome SVG vector icon library rendered via PySide6.QtSvg."""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_SVG_HEADER = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
    'fill="none" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round">'
)
_SVG_FOOTER = "</svg>"

ICONS: Dict[str, str] = {
    "import": (
        '<path d="M12 3v12"/>'
        '<path d="m7 10 5 5 5-5"/>'
        '<path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>'
    ),
    "scan": (
        '<path d="M3 7V5a2 2 0 0 1 2-2h2"/>'
        '<path d="M17 3h2a2 2 0 0 1 2 2v2"/>'
        '<path d="M21 17v2a2 2 0 0 1-2 2h-2"/>'
        '<path d="M7 21H5a2 2 0 0 1-2-2v-2"/>'
        '<path d="M7 12h10"/>'
    ),
    "cube": (
        '<path d="m21 8-9-5-9 5v8l9 5 9-5V8Z"/>'
        '<path d="m3 8 9 5 9-5"/>'
        '<path d="M12 13v8"/>'
    ),
    "shield-check": (
        '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/>'
        '<path d="m9 12 2 2 4-4"/>'
    ),
    "settings": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        'a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09'
        'a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06'
        'a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09'
        'a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06'
        'a1.65 1.65 0 0 0 1.82.33h.09a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09'
        'a1.65 1.65 0 0 0 1 1.51h.09a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06'
        'a1.65 1.65 0 0 0-.33 1.82v.09a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09'
        'a1.65 1.65 0 0 0-1.51 1Z"/>'
    ),
    "blueprint": (
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<path d="M3 10h18"/>'
        '<path d="M9 4v16"/>'
        '<path d="M13 14h4"/>'
        '<path d="M13 17h3"/>'
    ),
    "drawing": (
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/>'
        '<path d="M14 2v6h6"/>'
        '<path d="M8 13h8"/>'
        '<path d="M8 17h6"/>'
    ),
    "compare": (
        '<rect x="3" y="4" width="7" height="16" rx="1"/>'
        '<rect x="14" y="4" width="7" height="16" rx="1"/>'
        '<path d="M12 2v20"/>'
    ),
    "folder": (
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>'
    ),
    "export": (
        '<path d="M12 15V3"/>'
        '<path d="m7 8 5-5 5 5"/>'
        '<path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>'
    ),
    "copy": (
        '<rect x="9" y="9" width="11" height="11" rx="2"/>'
        '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>'
    ),
    "check": '<path d="m5 12 5 5L20 7"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="1.5"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-right": '<path d="m9 6 6 6-6 6"/>',
    "rotate-ccw": (
        '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/>'
        '<path d="M3 3v5h5"/>'
    ),
    "rotate-cw": (
        '<path d="M21 12a9 9 0 1 1-3-6.7L21 8"/>'
        '<path d="M21 3v5h-5"/>'
    ),
    "flip-180": (
        '<path d="m8 7 4-4 4 4"/>'
        '<path d="M12 3v18"/>'
        '<path d="m8 17 4 4 4-4"/>'
    ),
    "maximize": (
        '<path d="M8 3H5a2 2 0 0 0-2 2v3"/>'
        '<path d="M21 8V5a2 2 0 0 0-2-2h-3"/>'
        '<path d="M3 16v3a2 2 0 0 0 2 2h3"/>'
        '<path d="M16 21h3a2 2 0 0 0 2-2v-3"/>'
    ),
    "external-link": (
        '<path d="M14 4h6v6"/>'
        '<path d="M10 14 20 4"/>'
        '<path d="M18 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5"/>'
    ),
    "download": (
        '<path d="M12 3v12"/>'
        '<path d="m7 10 5 5 5-5"/>'
        '<path d="M5 20h14"/>'
    ),
    "dot": '<circle cx="12" cy="12" r="5" fill="currentColor" stroke="none"/>',
    "trash": (
        '<path d="M3 6h18"/>'
        '<path d="M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2"/>'
        '<path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/>'
        '<path d="M10 11v6"/>'
        '<path d="M14 11v6"/>'
    ),
    "list-checks": (
        '<path d="m3 7 2 2 4-4"/>'
        '<path d="m3 17 2 2 4-4"/>'
        '<path d="M13 6h8"/>'
        '<path d="M13 12h8"/>'
        '<path d="M13 18h8"/>'
    ),
    "palette": (
        '<circle cx="12" cy="12" r="9"/>'
        '<circle cx="8.5" cy="10.5" r="1" fill="currentColor"/>'
        '<circle cx="12" cy="8" r="1" fill="currentColor"/>'
        '<circle cx="15.5" cy="10.5" r="1" fill="currentColor"/>'
        '<circle cx="9.5" cy="14.5" r="1" fill="currentColor"/>'
        '<path d="M14.5 16.5a2 2 0 0 0 1.5-3.3"/>'
    ),
}

_ICON_CACHE: Dict[Tuple[str, str, Optional[str], int], QIcon] = {}


def _render_svg_pixmap(svg_body: str, color: str, size: int) -> QPixmap:
    svg_xml = f"{_SVG_HEADER}{svg_body}{_SVG_FOOTER}".replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg_xml.encode("utf-8")))
    if not renderer.isValid():
        raise ValueError(f"Invalid SVG definition while rendering icon with color={color!r}")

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
    return pm


def make_icon(
    name: str,
    color: str,
    disabled_color: Optional[str] = None,
    size: int = 16,
) -> QIcon:
    """Return a cached crisp HiDPI monochrome QIcon rendered from ICONS[name]."""
    if name not in ICONS:
        raise KeyError(f"Unknown icon name: {name!r}")
    key = (name, color, disabled_color, size)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    body = ICONS[name]
    icon = QIcon()
    normal_pm = _render_svg_pixmap(body, color, size)
    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.On)
    icon.addPixmap(normal_pm, QIcon.Mode.Active, QIcon.State.Off)
    icon.addPixmap(normal_pm, QIcon.Mode.Active, QIcon.State.On)
    if disabled_color:
        disabled_pm = _render_svg_pixmap(body, disabled_color, size)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.Off)
        icon.addPixmap(disabled_pm, QIcon.Mode.Disabled, QIcon.State.On)
    _ICON_CACHE[key] = icon
    return icon
