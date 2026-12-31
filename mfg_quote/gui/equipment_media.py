"""Cached PySide6 equipment photo loading, custom image import, and zoom dialog."""

from __future__ import annotations

import hashlib
import io
import re
from collections import OrderedDict
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageOps, UnidentifiedImageError
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import mfg_quote
from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import EquipmentPreset

_PIXMAP_CACHE_MAX = 256
_ICON_CACHE_MAX = 256
_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_-]+")

_PIXMAP_CACHE: "OrderedDict[Tuple[str, int, int, int], QPixmap]" = OrderedDict()
_ICON_CACHE: "OrderedDict[Tuple[str, int, int, int], QIcon]" = OrderedDict()


def _cache_key(resolved: Path, w: int, h: int) -> Optional[Tuple[str, int, int, int]]:
    try:
        st = resolved.stat()
        return (str(resolved.resolve()), st.st_mtime_ns, int(w), int(h))
    except OSError:
        return None


def _put_lru(cache: OrderedDict, key: Tuple[str, int, int, int], value: object, max_size: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def load_equipment_pixmap(
    eq: Optional[EquipmentPreset],
    w: int,
    h: int,
) -> Optional[QPixmap]:
    """Load and aspect-fit an equipment photo into a bounded LRU-cached QPixmap."""
    if eq is None or w <= 0 or h <= 0:
        return None
    resolved = eq.resolve_image_path()
    if resolved is None:
        return None
    key = _cache_key(resolved, w, h)
    if key is None:
        return None

    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        _PIXMAP_CACHE.move_to_end(key)
        return cached

    raw_pix = QPixmap(str(resolved))
    if raw_pix.isNull():
        return None
    scaled = raw_pix.scaled(
        int(w),
        int(h),
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    if scaled.isNull():
        return None
    _put_lru(_PIXMAP_CACHE, key, scaled, _PIXMAP_CACHE_MAX)
    return scaled


def load_equipment_icon(
    eq: Optional[EquipmentPreset],
    w: int = 36,
    h: int = 27,
) -> QIcon:
    """Load an equipment thumbnail centered onto a w×h transparent canvas as a cached QIcon."""
    if eq is None or w <= 0 or h <= 0:
        return QIcon()
    resolved = eq.resolve_image_path()
    if resolved is None:
        return QIcon()
    key = _cache_key(resolved, w, h)
    if key is None:
        return QIcon()

    cached = _ICON_CACHE.get(key)
    if cached is not None:
        _ICON_CACHE.move_to_end(key)
        return cached

    scaled = load_equipment_pixmap(eq, w, h)
    if scaled is None or scaled.isNull():
        return QIcon()

    canvas = QPixmap(int(w), int(h))
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        x = (int(w) - scaled.width()) // 2
        y = (int(h) - scaled.height()) // 2
        painter.drawPixmap(x, y, scaled)
    finally:
        painter.end()

    icon = QIcon(canvas)
    _put_lru(_ICON_CACHE, key, icon, _ICON_CACHE_MAX)
    return icon


def import_custom_equipment_image(
    src_path: Path | str,
    code: str,
    custom_dir: Optional[Path] = None,
) -> str:
    """Validate, EXIF-orient, flatten alpha, resize <= 800×600 RGB JPEG, and save into custom_dir."""
    src = Path(src_path)
    if not src.is_file():
        raise ValueError(f"设备图片文件不存在: {src}")

    try:
        with Image.open(src) as raw_img:
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img.copy()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
        raise ValueError(f"无法解码设备图片文件 ({src.name}): {exc}") from exc

    rgb.thumbnail((800, 600), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=86, optimize=True)
    jpeg_bytes = buf.getvalue()

    safe_code = _SAFE_CODE_RE.sub("_", str(code or "").strip()).strip("_") or "EQ"
    short_hash = hashlib.sha256(jpeg_bytes).hexdigest()[:8]

    app_root = mfg_quote.APP_ROOT
    target_dir = (
        Path(custom_dir)
        if custom_dir is not None
        else (app_root / "assets" / "equipment" / "custom")
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{safe_code}_{short_hash}.jpg"
    out_path.write_bytes(jpeg_bytes)

    resolved_out = out_path.resolve()
    try:
        rel = resolved_out.relative_to(app_root.resolve())
        return rel.as_posix()
    except ValueError:
        return str(resolved_out)


class EquipmentImageZoomDialog(QDialog):
    """Resizable zoomable equipment photo viewer."""

    def __init__(
        self,
        title: str,
        image_path: Path | str,
        parent: Optional[QWidget] = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"设备实景图放大查看 — {title}")
        self.resize(920, 700)
        self._pixmap = QPixmap(str(image_path))
        self._zoom = 1.0
        pal = palette or get_theme_palette("dark_cad")

        lay = QVBoxLayout(self)
        bar = QHBoxLayout()
        btn_in = QPushButton("放大")
        btn_in.setIcon(make_icon("zoom-in", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        btn_in.setIconSize(QSize(14, 14))
        btn_out = QPushButton("缩小")
        btn_out.setIcon(make_icon("zoom-out", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        btn_out.setIconSize(QSize(14, 14))
        btn_fit = QPushButton("适应窗口")
        btn_fit.setIcon(make_icon("maximize", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        btn_fit.setIconSize(QSize(14, 14))
        btn_100 = QPushButton("100%")
        self.zoom_lbl = QLabel("100%")
        self.zoom_lbl.setObjectName("mutedLabel")
        btn_in.clicked.connect(lambda: self._set_zoom(self._zoom * 1.25))
        btn_out.clicked.connect(lambda: self._set_zoom(self._zoom / 1.25))
        btn_fit.clicked.connect(self._fit_window)
        btn_100.clicked.connect(lambda: self._set_zoom(1.0))
        for b in (btn_in, btn_out, btn_fit, btn_100):
            bar.addWidget(b)
        bar.addStretch(1)
        bar.addWidget(self.zoom_lbl)
        lay.addLayout(bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_label = QLabel()
        self.img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.img_label)
        lay.addWidget(self.scroll, 1)

        if self._pixmap.isNull():
            self.img_label.setText("无法解码设备图片")
            self.img_label.adjustSize()
        else:
            self._fit_window()

    def _fit_window(self) -> None:
        if self._pixmap.isNull():
            return
        vw = max(400, self.width() - 60)
        vh = max(300, self.height() - 100)
        scale = min(
            vw / max(1, self._pixmap.width()),
            vh / max(1, self._pixmap.height()),
            1.5,
        )
        self._set_zoom(max(0.15, scale))

    def _set_zoom(self, factor: float) -> None:
        if self._pixmap.isNull():
            return
        self._zoom = max(0.1, min(4.0, factor))
        w = max(1, int(self._pixmap.width() * self._zoom))
        h = max(1, int(self._pixmap.height() * self._zoom))
        self.img_label.setPixmap(
            self._pixmap.scaled(
                w,
                h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        self.img_label.resize(w, h)
        self.zoom_lbl.setText(f"{int(round(self._zoom * 100))}%")
