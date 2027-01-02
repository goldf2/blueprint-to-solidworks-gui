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
    "refresh": (
        '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/>'
        '<path d="M21 3v5h-5"/>'
        '<path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/>'
        '<path d="M8 16H3v5"/>'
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
    "crosshair": (
        '<circle cx="12" cy="12" r="7"/>'
        '<path d="M12 2v4"/>'
        '<path d="M12 18v4"/>'
        '<path d="M2 12h4"/>'
        '<path d="M18 12h4"/>'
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
    "database": (
        '<ellipse cx="12" cy="5" rx="8" ry="3"/>'
        '<path d="M4 5v14c0 1.66 3.58 3 8 3s8-1.34 8-3V5"/>'
        '<path d="M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3"/>'
    ),
    "sidebar": (
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<path d="M9 4v16"/>'
    ),
    "compass": (
        '<circle cx="12" cy="12" r="9"/>'
        '<polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/>'
    ),
    "package": (
        '<path d="M16.5 9.4 7.5 4.21"/>'
        '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/>'
        '<path d="M3.27 6.96 12 12.01l8.73-5.05"/>'
        '<path d="M12 22.08V12"/>'
    ),
    "clock": (
        '<circle cx="12" cy="12" r="9"/>'
        '<path d="M12 7v5l3 2"/>'
    ),
    "folder-open": (
        '<path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2"/>'
    ),
    "tag": (
        '<path d="M12.586 2.586A2 2 0 0 0 11.172 2H4a2 2 0 0 0-2 2v7.172a2 2 0 0 0 .586 1.414l8.704 8.704a2.426 2.426 0 0 0 3.42 0l6.58-6.58a2.426 2.426 0 0 0 0-3.42z"/>'
        '<circle cx="7.5" cy="7.5" r="1" fill="currentColor"/>'
    ),
    "ban": (
        '<circle cx="12" cy="12" r="9"/>'
        '<path d="m5.64 5.64 12.72 12.72"/>'
    ),
    "pause": (
        '<rect x="6" y="4" width="4" height="16" rx="1"/>'
        '<rect x="14" y="4" width="4" height="16" rx="1"/>'
    ),
    "play": (
        '<polygon points="6 4 20 12 6 20 6 4"/>'
    ),
    "arrow-up": (
        '<path d="M12 19V5"/>'
        '<path d="m5 12 7-7 7 7"/>'
    ),
    "arrow-down": (
        '<path d="M12 5v14"/>'
        '<path d="m19 12-7 7-7-7"/>'
    ),
    "arrow-up-to-line": (
        '<path d="M5 3h14"/>'
        '<path d="m18 13-6-6-6 6"/>'
        '<path d="M12 7v14"/>'
    ),
    "list-ordered": (
        '<path d="M10 6h11"/>'
        '<path d="M10 12h11"/>'
        '<path d="M10 18h11"/>'
        '<path d="M4 6h1v4"/>'
        '<path d="M4 10h2"/>'
        '<path d="M6 18H4c0-1 2-2 2-3s-1-1.5-2-1"/>'
    ),
    "layers": (
        '<polygon points="12 2 2 7 12 12 22 7 12 2"/>'
        '<polyline points="2 12 12 17 22 12"/>'
        '<polyline points="2 17 12 22 22 17"/>'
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
