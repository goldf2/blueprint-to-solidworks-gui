"""Interactive zoomable, pannable, rotatable blueprint viewer and popout zoom dialog."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageOps, UnidentifiedImageError
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QDialog,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from mfg_quote.gui.icons import make_icon
from mfg_quote.gui.styles import ThemePalette, get_theme_palette

SAFE_BLUEPRINT_EXTS = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".webp",
    ".tif",
    ".tiff",
    ".gif",
    ".pdf",
})


def is_safe_blueprint_file(path_str: str) -> bool:
    """Validate that a blueprint path (and resolved symlink target) is a local regular image/PDF file."""
    raw = str(path_str or "").strip()
    if not raw or "\x00" in raw:
        return False
    if raw.startswith(("\\\\", "//", "\\/", "/\\")):
        return False
    p = Path(raw)
    if p.drive.startswith(("\\\\", "//")):
        return False
    if p.suffix.lower() not in SAFE_BLUEPRINT_EXTS:
        return False
    try:
        if not p.is_file():
            return False
        resolved = p.resolve()
        resolved_str = str(resolved)
        if not resolved_str or resolved_str.startswith(("\\\\", "//", "\\/", "/\\")):
            return False
        if resolved.drive.startswith(("\\\\", "//")):
            return False
        if resolved.suffix.lower() not in SAFE_BLUEPRINT_EXTS:
            return False
        return resolved.is_file()
    except OSError:
        return False


def _pil_to_qpixmap(pil_img: Image.Image) -> QPixmap:
    rgb = pil_img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())


def load_oriented_blueprint_pixmap(
    image_path: str | Path,
    rotation_deg: int = 0,
    max_side: int = 4096,
) -> Tuple[QPixmap, int, int]:
    """Load an image with EXIF auto-orientation, lossless 90/180/270 rotation, and smooth scaling."""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"蓝图文件不存在: {path}")

    with Image.open(path) as raw_img:
        raw_img.load()
        img = ImageOps.exif_transpose(raw_img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            rgb = bg
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img.copy()

    rot = rotation_deg % 360
    if rot == 90:
        rgb = rgb.transpose(Image.Transpose.ROTATE_270)
    elif rot == 180:
        rgb = rgb.transpose(Image.Transpose.ROTATE_180)
    elif rot == 270:
        rgb = rgb.transpose(Image.Transpose.ROTATE_90)
    elif rot != 0:
        rgb = rgb.rotate(-rot, expand=True, fillcolor=(255, 255, 255))

    if max(rgb.width, rgb.height) > max_side:
        rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    return _pil_to_qpixmap(rgb), rgb.width, rgb.height


class _ZoomGraphicsView(QGraphicsView):
    """Smooth pan/zoom viewport anchored under cursor."""

    user_zoomed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("viewportCanvas")
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)

    def zoom_by(self, factor: float) -> None:
        cur_scale = abs(self.transform().m11())
        target = cur_scale * factor
        if (factor < 1.0 and target < 0.04) or (factor > 1.0 and target > 24.0):
            return
        self.scale(factor, factor)
        self.user_zoomed.emit()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return
        factor = 1.18 if delta > 0 else 1.0 / 1.18
        self.zoom_by(factor)
        event.accept()


class BlueprintViewerWidget(QWidget):
    """Interactive zoomable/pannable/rotatable blueprint canvas with theme-aware SVG toolbar."""

    rotation_changed = Signal(int)

    def __init__(
        self,
        *,
        allow_popout: bool = True,
        show_zoom_buttons: bool = False,
        compact_toolbar: bool = False,
        empty_hint: str = "暂无蓝图预览",
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._allow_popout = allow_popout
        self._show_zoom_buttons = show_zoom_buttons
        self._compact_toolbar = bool(compact_toolbar)
        self._empty_hint = empty_hint
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._image_path: str = ""
        self._title: str = ""
        self._rotation_deg: int = 0
        self._user_zoomed: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        self.lbl_info = QLabel(empty_hint)
        self.lbl_info.setObjectName("mutedLabel")

        bar = QHBoxLayout()
        bar.setContentsMargins(2, 0, 2, 0)
        bar.setSpacing(4)

        if self._compact_toolbar:
            self.lbl_info.setMinimumWidth(0)
            self.lbl_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            layout.addWidget(self.lbl_info)
        else:
            bar.addWidget(self.lbl_info, 1)

        def _configure_btn(btn: QPushButton, tooltip: str) -> None:
            btn.setProperty("compact", "true")
            btn.setToolTip(tooltip)
            if self._compact_toolbar:
                btn.setText("")
                btn.setFixedSize(28, 26)
                btn.setIconSize(QSize(14, 14))
                btn.setStyleSheet("QPushButton { padding: 0px; }")
            else:
                btn.setFixedHeight(26)
                btn.setIconSize(QSize(13, 13))

        self.btn_zoom_in: Optional[QPushButton] = None
        self.btn_zoom_out: Optional[QPushButton] = None
        if show_zoom_buttons:
            self.btn_zoom_in = QPushButton("放大")
            _configure_btn(self.btn_zoom_in, "放大蓝图")
            self.btn_zoom_in.clicked.connect(self.zoom_in)
            bar.addWidget(self.btn_zoom_in)

            self.btn_zoom_out = QPushButton("缩小")
            _configure_btn(self.btn_zoom_out, "缩小蓝图")
            self.btn_zoom_out.clicked.connect(self.zoom_out)
            bar.addWidget(self.btn_zoom_out)

        self.btn_ccw = QPushButton("左旋 90°")
        self.btn_cw = QPushButton("右旋 90°")
        self.btn_180 = QPushButton("180°")
        self.btn_fit = QPushButton("适应窗口")

        self.btn_ccw.clicked.connect(lambda: self.rotate_by(270))
        self.btn_cw.clicked.connect(lambda: self.rotate_by(90))
        self.btn_180.clicked.connect(lambda: self.rotate_by(180))
        self.btn_fit.clicked.connect(self.fit_to_view)

        for btn, tip in (
            (self.btn_ccw, "向左旋转 90°"),
            (self.btn_cw, "向右旋转 90°"),
            (self.btn_180, "旋转 180°"),
            (self.btn_fit, "适应窗口大小"),
        ):
            _configure_btn(btn, tip)
            bar.addWidget(btn)

        self.btn_popout: Optional[QPushButton] = None
        if allow_popout:
            self.btn_popout = QPushButton("弹窗大图")
            _configure_btn(self.btn_popout, "在弹窗中查看大图")
            self.btn_popout.clicked.connect(self.open_zoom_dialog)
            bar.addWidget(self.btn_popout)

        if self._compact_toolbar:
            bar.addStretch(1)

        layout.addLayout(bar)

        self.scene = QGraphicsScene(self)
        self.pixmap_item = QGraphicsPixmapItem()
        self.scene.addItem(self.pixmap_item)

        self.view = _ZoomGraphicsView(self)
        self.view.setScene(self.scene)
        self.view.user_zoomed.connect(self._on_user_zoomed)
        layout.addWidget(self.view, 1)

        self._set_controls_enabled(False)
        self.apply_theme(self._palette)

    def _on_user_zoomed(self) -> None:
        self._user_zoomed = True

    def _set_controls_enabled(self, enabled: bool) -> None:
        for btn in (self.btn_ccw, self.btn_cw, self.btn_180, self.btn_fit):
            btn.setEnabled(enabled)
        if self.btn_zoom_in is not None:
            self.btn_zoom_in.setEnabled(enabled)
        if self.btn_zoom_out is not None:
            self.btn_zoom_out.setEnabled(enabled)
        if self.btn_popout is not None:
            self.btn_popout.setEnabled(enabled)

    def apply_theme(self, palette: ThemePalette) -> None:
        """Apply ThemePalette canvas background and re-render all toolbar SVG icons."""
        self._palette = palette
        self.view.setBackgroundBrush(QColor(palette.canvas_bg))
        fg = palette.text_secondary
        dis = palette.text_disabled
        self.btn_ccw.setIcon(make_icon("rotate-ccw", fg, disabled_color=dis, size=13))
        self.btn_cw.setIcon(make_icon("rotate-cw", fg, disabled_color=dis, size=13))
        self.btn_180.setIcon(make_icon("flip-180", fg, disabled_color=dis, size=13))
        self.btn_fit.setIcon(make_icon("maximize", fg, disabled_color=dis, size=13))
        if self.btn_zoom_in is not None:
            self.btn_zoom_in.setIcon(make_icon("zoom-in", fg, disabled_color=dis, size=13))
        if self.btn_zoom_out is not None:
            self.btn_zoom_out.setIcon(make_icon("zoom-out", fg, disabled_color=dis, size=13))
        if self.btn_popout is not None:
            self.btn_popout.setIcon(make_icon("external-link", fg, disabled_color=dis, size=13))

    def has_image(self) -> bool:
        return not self.pixmap_item.pixmap().isNull()

    def current_image_path(self) -> str:
        return self._image_path

    def rotation_deg(self) -> int:
        return self._rotation_deg

    def set_image(
        self,
        path: Optional[str],
        title: str = "",
        rotation_deg: int = 0,
    ) -> bool:
        """Load and display a blueprint image cleanly; returns True if loaded."""
        self._image_path = str(path or "").strip()
        self._title = str(title or "").strip()
        self._rotation_deg = int(rotation_deg) % 360
        self._user_zoomed = False

        if not self._image_path:
            self.pixmap_item.setPixmap(QPixmap())
            self.scene.setSceneRect(0, 0, 1, 1)
            self.lbl_info.setText(self._empty_hint)
            self.lbl_info.setToolTip("")
            self._set_controls_enabled(False)
            return False

        img_file = Path(self._image_path)
        if not img_file.is_file():
            self.pixmap_item.setPixmap(QPixmap())
            self.scene.setSceneRect(0, 0, 1, 1)
            self.lbl_info.setText(f"未找到蓝图文件: {img_file.name}")
            self.lbl_info.setToolTip(self._image_path)
            self._set_controls_enabled(False)
            return False

        try:
            pm, width, height = load_oriented_blueprint_pixmap(img_file, self._rotation_deg)
            if pm.isNull():
                raise ValueError("无法生成有效图像缓冲区")
            self.pixmap_item.setPixmap(pm)
            self.scene.setSceneRect(pm.rect())
            self._set_controls_enabled(True)
            self.fit_to_view()
            label_head = self._title or img_file.name
            rot_txt = f" | 旋转 {self._rotation_deg}°" if self._rotation_deg else ""
            self.lbl_info.setText(f"{label_head} ({width}x{height}{rot_txt})")
            self.lbl_info.setToolTip(self._image_path)
            return True
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            ValueError,
            SyntaxError,
        ) as exc:
            self.pixmap_item.setPixmap(QPixmap())
            self.scene.setSceneRect(0, 0, 1, 1)
            self.lbl_info.setText(f"蓝图加载失败: {exc}")
            self.lbl_info.setToolTip(self._image_path)
            self._set_controls_enabled(False)
            return False

    def rotate_by(self, delta_deg: int) -> int:
        """Rotate currently displayed blueprint by delta_deg (mod 360) and reload."""
        if not self._image_path or not self.has_image():
            return self._rotation_deg
        new_rot = (self._rotation_deg + int(delta_deg)) % 360
        self.set_image(self._image_path, title=self._title, rotation_deg=new_rot)
        self.rotation_changed.emit(self._rotation_deg)
        return self._rotation_deg

    def zoom_in(self) -> None:
        if self.has_image():
            self.view.zoom_by(1.25)

    def zoom_out(self) -> None:
        if self.has_image():
            self.view.zoom_by(1.0 / 1.25)

    def fit_to_view(self) -> None:
        """Reset zoom/pan transform and fit full blueprint inside viewport."""
        self._user_zoomed = False
        if not self.pixmap_item.pixmap().isNull():
            self.view.resetTransform()
            self.view.fitInView(self.pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def open_zoom_dialog(self) -> None:
        """Open a resizable modal BlueprintZoomDialog seeded with current image & rotation."""
        if not self._image_path or not self.has_image():
            return
        dlg = BlueprintZoomDialog(
            self._title or Path(self._image_path).name,
            self._image_path,
            rotation_deg=self._rotation_deg,
            palette=self._palette,
            parent=self,
        )
        dlg.exec()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._user_zoomed:
            self.fit_to_view()
            QTimer.singleShot(0, self.fit_to_view)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._user_zoomed and self.has_image():
            self.fit_to_view()


class BlueprintZoomDialog(QDialog):
    """Resizable interactive zoomable/pannable/rotatable blueprint popout dialog."""

    def __init__(
        self,
        title: str,
        image_path: str,
        rotation_deg: int = 0,
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"蓝图放大查看 — {title}")
        self.resize(1120, 780)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self.viewer = BlueprintViewerWidget(
            allow_popout=False,
            show_zoom_buttons=True,
            empty_hint="无法解码蓝图文件",
            palette=palette or get_theme_palette("dark_cad"),
            parent=self,
        )
        self.viewer.set_image(image_path, title=title, rotation_deg=rotation_deg)
        lay.addWidget(self.viewer, 1)

    def apply_theme(self, palette: ThemePalette) -> None:
        self.viewer.apply_theme(palette)
