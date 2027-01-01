"""Interactive zoomable, pannable, rotatable blueprint & preview image viewer."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import os
import threading
import weakref
from typing import Dict, List, Optional, Sequence, Tuple

import shiboken6
from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..config import canonicalize_path
from ..image_utils import load_oriented_pil_image
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette

_PREVIEW_CACHE_MAX_ENTRIES: int = 24
_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE: "OrderedDict[Tuple[str, int, int, int, int], QImage]" = OrderedDict()

_MARKER_INDEX_DATA_KEY: int = 1001


@dataclass
class DefectMarker:
    """Normalized [y1, x1, y2, x2] (0-1000) defect overlay marker for ImageViewerWidget."""

    index: int
    bbox: Tuple[int, int, int, int]
    label: str = ""
    severity: str = "critical"
    source: str = "ai"


def _marker_base_color(marker: DefectMarker) -> QColor:
    if marker.source == "manual":
        return QColor(234, 88, 12)  # orange-red for manual boxes
    if marker.severity == "warning":
        return QColor(217, 119, 6)  # amber
    if marker.severity == "info":
        return QColor(37, 99, 235)  # blue
    return QColor(220, 38, 38)  # crimson

_PREVIEW_POOL_LOCK = threading.Lock()
_PREVIEW_POOL: Optional[QThreadPool] = None


def _get_preview_pool() -> QThreadPool:
    global _PREVIEW_POOL
    with _PREVIEW_POOL_LOCK:
        if _PREVIEW_POOL is None or not shiboken6.isValid(_PREVIEW_POOL):
            pool = QThreadPool()
            pool.setMaxThreadCount(2)
            _PREVIEW_POOL = pool
        return _PREVIEW_POOL


def _make_preview_cache_key(
    path: str, rotation_deg: int, max_side: int
) -> Optional[Tuple[str, int, int, int, int]]:
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    canon = canonicalize_path(path) or os.path.abspath(path)
    return (
        os.path.normcase(canon),
        int(st.st_mtime_ns),
        int(st.st_size),
        int(rotation_deg) % 360,
        int(max_side),
    )


def _cache_get(key: Optional[Tuple[str, int, int, int, int]]) -> Optional[QImage]:
    if key is None:
        return None
    with _PREVIEW_CACHE_LOCK:
        img = _PREVIEW_CACHE.get(key)
        if img is not None:
            _PREVIEW_CACHE.move_to_end(key)
        return img


def _cache_put(key: Optional[Tuple[str, int, int, int, int]], qimg: QImage) -> None:
    if key is None or qimg.isNull():
        return
    with _PREVIEW_CACHE_LOCK:
        _PREVIEW_CACHE[key] = qimg
        _PREVIEW_CACHE.move_to_end(key)
        while len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX_ENTRIES:
            _PREVIEW_CACHE.popitem(last=False)


def pil_to_qimage(pil_img) -> QImage:
    """Convert a PIL image to an independent deep-copied QImage safe to pass across threads."""
    rgb = pil_img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888)
    return qimg.copy()


def pil_to_qpixmap(pil_img) -> QPixmap:
    return QPixmap.fromImage(pil_to_qimage(pil_img))


class _PreviewLoadSignals(QObject):
    loaded = Signal(int, object, str, int, object)  # gen, cache_key, path, rot, QImage
    failed = Signal(int, str, str)  # gen, path, err_msg
    settled = Signal()


class _PreviewLoadRunnable(QRunnable):
    def __init__(
        self,
        viewer_ref: "weakref.ref[ImageViewerWidget]",
        gen: int,
        path: str,
        rotation_deg: int,
        max_side: int,
        cache_key: Optional[Tuple[str, int, int, int, int]],
    ):
        super().__init__()
        self._viewer_ref = viewer_ref
        self.gen = gen
        self.path = path
        self.rotation_deg = rotation_deg % 360
        self.max_side = max_side
        self.cache_key = cache_key
        self.signals = _PreviewLoadSignals()
        self.setAutoDelete(False)

    def _is_stale(self) -> bool:
        viewer = self._viewer_ref()
        if viewer is None or not shiboken6.isValid(viewer):
            return True
        return viewer._load_gen != self.gen

    def _safe_emit(self, sig, *args) -> None:
        if not shiboken6.isValid(self.signals):
            return
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def run(self) -> None:
        try:
            if self._is_stale():
                return
            pil_img = load_oriented_pil_image(
                self.path, self.rotation_deg, max_side=self.max_side
            )
            try:
                if self._is_stale():
                    return
                qimg = pil_to_qimage(pil_img)
            finally:
                try:
                    pil_img.close()
                except Exception:
                    pass
            if self._is_stale():
                return
            self._safe_emit(
                self.signals.loaded,
                self.gen,
                self.cache_key,
                self.path,
                self.rotation_deg,
                qimg,
            )
        except Exception as exc:
            if not self._is_stale():
                self._safe_emit(self.signals.failed, self.gen, self.path, str(exc))
        finally:
            self._safe_emit(self.signals.settled)


class _ZoomGraphicsView(QGraphicsView):
    marker_clicked = Signal(int)
    box_drawn = Signal(int, int, int, int)
    draw_mode_exited = Signal()

    def __init__(self, pixmap_item: QGraphicsPixmapItem, parent=None):
        super().__init__(parent)
        self._pixmap_item = pixmap_item
        self._draw_box_mode: bool = False
        self._drag_origin: Optional[QPointF] = None
        self._rubber_item: Optional[QGraphicsRectItem] = None
        self.setObjectName("viewportCanvas")
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)

    def _clear_rubberband(self) -> None:
        if self._rubber_item is not None:
            sc = self.scene()
            if sc is not None and self._rubber_item.scene() is sc:
                sc.removeItem(self._rubber_item)
            self._rubber_item = None
        self._drag_origin = None

    def set_draw_box_mode(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._draw_box_mode == flag:
            return
        self._draw_box_mode = flag
        self._clear_rubberband()
        if flag:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().unsetCursor()

    def _clamp_to_pixmap(self, pt: QPointF) -> Optional[QPointF]:
        pm = self._pixmap_item.pixmap()
        if pm.isNull():
            return None
        rect = self._pixmap_item.boundingRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return None
        x = max(rect.left(), min(rect.right(), pt.x()))
        y = max(rect.top(), min(rect.bottom(), pt.y()))
        return QPointF(x, y)

    def wheelEvent(self, event: QWheelEvent):
        factor = 1.18 if event.angleDelta().y() > 0 else 1.0 / 1.18
        self.scale(factor, factor)

    def keyPressEvent(self, event: QKeyEvent):
        if self._draw_box_mode and event.key() == Qt.Key.Key_Escape:
            self.set_draw_box_mode(False)
            self.draw_mode_exited.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        if self._draw_box_mode and event.button() == Qt.MouseButton.LeftButton:
            pos_scene = self.mapToScene(event.position().toPoint())
            clamped = self._clamp_to_pixmap(pos_scene)
            if clamped is not None and self.scene() is not None:
                self._clear_rubberband()
                self._drag_origin = clamped
                pen = QPen(QColor(220, 38, 38), 2.0, Qt.PenStyle.DashLine)
                pen.setCosmetic(True)
                rect_item = QGraphicsRectItem(QRectF(clamped, clamped))
                rect_item.setPen(pen)
                rect_item.setBrush(QBrush(QColor(220, 38, 38, 35)))
                rect_item.setZValue(50)
                self.scene().addItem(rect_item)
                self._rubber_item = rect_item
                event.accept()
                return
        elif event.button() == Qt.MouseButton.LeftButton and self.scene() is not None:
            hit_items = self.items(event.position().toPoint())
            for it in hit_items:
                idx_val = it.data(_MARKER_INDEX_DATA_KEY)
                if isinstance(idx_val, int):
                    self.marker_clicked.emit(idx_val)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._draw_box_mode and self._drag_origin is not None and self._rubber_item is not None:
            pos_scene = self.mapToScene(event.position().toPoint())
            clamped = self._clamp_to_pixmap(pos_scene)
            if clamped is not None:
                self._rubber_item.setRect(QRectF(self._drag_origin, clamped).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if (
            self._draw_box_mode
            and event.button() == Qt.MouseButton.LeftButton
            and self._drag_origin is not None
        ):
            pos_scene = self.mapToScene(event.position().toPoint())
            clamped = self._clamp_to_pixmap(pos_scene)
            origin = self._drag_origin
            self._clear_rubberband()
            if clamped is not None:
                pm_rect = self._pixmap_item.boundingRect()
                if pm_rect.width() > 0 and pm_rect.height() > 0:
                    box = QRectF(origin, clamped).normalized()
                    x1 = max(0, min(1000, int(round((box.left() - pm_rect.left()) / pm_rect.width() * 1000.0))))
                    y1 = max(0, min(1000, int(round((box.top() - pm_rect.top()) / pm_rect.height() * 1000.0))))
                    x2 = max(0, min(1000, int(round((box.right() - pm_rect.left()) / pm_rect.width() * 1000.0))))
                    y2 = max(0, min(1000, int(round((box.bottom() - pm_rect.top()) / pm_rect.height() * 1000.0))))
                    if (x2 - x1) >= 8 and (y2 - y1) >= 8:
                        self.box_drawn.emit(y1, x1, y2, x2)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ImageViewerWidget(QWidget):
    """Reusable image preview widget with zoom/pan, optional rotation, defect markers, and box drawing."""

    rotation_changed = Signal(int)
    marker_clicked = Signal(int)
    box_drawn = Signal(int, int, int, int)

    def __init__(
        self,
        allow_rotate: bool = False,
        empty_hint: str = "暂无图片",
        palette: Optional[ThemePalette] = None,
        allow_draw_box: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self._allow_rotate = allow_rotate
        self._allow_draw_box = allow_draw_box
        self._empty_hint = empty_hint
        self._image_path: str = ""
        self._rotation_deg: int = 0
        self._load_gen: int = 0
        self._active_runnables: List[_PreviewLoadRunnable] = []
        self._btn_ccw: Optional[QPushButton] = None
        self._btn_cw: Optional[QPushButton] = None
        self._btn_180: Optional[QPushButton] = None
        self._btn_draw_box: Optional[QPushButton] = None
        self._markers: List[DefectMarker] = []
        self._highlighted_marker_idx: Optional[int] = None
        self._marker_items: List[QGraphicsItem] = []
        self._marker_rect_by_idx: Dict[int, QGraphicsRectItem] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.lbl_info = QLabel(empty_hint)
        self.lbl_info.setObjectName("mutedLabel")
        self.lbl_info.setMinimumWidth(0)
        self.lbl_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_info.setToolTip(empty_hint)
        bar.addWidget(self.lbl_info, stretch=1)

        if allow_rotate:
            self._btn_ccw = QPushButton("左旋 90°")
            self._btn_cw = QPushButton("右旋 90°")
            self._btn_180 = QPushButton("180°")
            self._btn_ccw.clicked.connect(lambda: self._rotate_by(270))
            self._btn_cw.clicked.connect(lambda: self._rotate_by(90))
            self._btn_180.clicked.connect(lambda: self._rotate_by(180))
            for b in (self._btn_ccw, self._btn_cw, self._btn_180):
                b.setObjectName("viewerToolBtn")
                b.setFixedHeight(26)
                b.setIconSize(QSize(13, 13))
                bar.addWidget(b)

        if allow_draw_box:
            self._btn_draw_box = QPushButton("框选缺陷")
            self._btn_draw_box.setObjectName("viewerToolBtn")
            self._btn_draw_box.setCheckable(True)
            self._btn_draw_box.setFixedHeight(26)
            self._btn_draw_box.setIconSize(QSize(13, 13))
            self._btn_draw_box.setToolTip("拖拽鼠标在图上框选漏画/画错位置（Esc 退出框选）")
            self._btn_draw_box.toggled.connect(self._on_draw_box_toggled)
            bar.addWidget(self._btn_draw_box)

        self._btn_fit = QPushButton("适应窗口")
        self._btn_fit.setObjectName("viewerToolBtn")
        self._btn_fit.setFixedHeight(26)
        self._btn_fit.setIconSize(QSize(13, 13))
        self._btn_fit.clicked.connect(self.fit_to_view)
        bar.addWidget(self._btn_fit)
        layout.addLayout(bar)

        self.scene = QGraphicsScene(self)
        self.pixmap_item = QGraphicsPixmapItem()
        self.scene.addItem(self.pixmap_item)

        self.view = _ZoomGraphicsView(self.pixmap_item, self)
        self.view.setScene(self.scene)
        self.view.marker_clicked.connect(self.marker_clicked.emit)
        self.view.box_drawn.connect(self.box_drawn.emit)
        self.view.draw_mode_exited.connect(self._on_view_draw_mode_exited)
        layout.addWidget(self.view, stretch=1)

        self.apply_theme(palette or get_theme_palette("dark_cad"))

    @classmethod
    def clear_preview_cache(cls) -> None:
        with _PREVIEW_CACHE_LOCK:
            _PREVIEW_CACHE.clear()

    @classmethod
    def preview_cache_size(cls) -> int:
        with _PREVIEW_CACHE_LOCK:
            return len(_PREVIEW_CACHE)

    @classmethod
    def is_preview_cached(cls, path: str, rotation_deg: int = 0, max_side: int = 2400) -> bool:
        key = _make_preview_cache_key(path, rotation_deg, max_side)
        if key is None:
            return False
        with _PREVIEW_CACHE_LOCK:
            return key in _PREVIEW_CACHE

    @classmethod
    def shutdown_preview_pool(cls, timeout_ms: int = 1500) -> bool:
        with _PREVIEW_POOL_LOCK:
            pool = _PREVIEW_POOL
        if pool is None or not shiboken6.isValid(pool):
            return True
        pool.clear()
        return bool(pool.waitForDone(max(50, int(timeout_ms))))

    def apply_theme(self, palette: ThemePalette):
        self.view.setBackgroundBrush(QColor(palette.canvas_bg))
        fg = palette.text_secondary
        dis = palette.text_disabled
        if self._btn_ccw is not None:
            self._btn_ccw.setIcon(make_icon("rotate-ccw", fg, disabled_color=dis, size=14))
        if self._btn_cw is not None:
            self._btn_cw.setIcon(make_icon("rotate-cw", fg, disabled_color=dis, size=14))
        if self._btn_180 is not None:
            self._btn_180.setIcon(make_icon("flip-180", fg, disabled_color=dis, size=14))
        if self._btn_draw_box is not None:
            self._btn_draw_box.setIcon(make_icon("crosshair", fg, disabled_color=dis, size=14))
        self._btn_fit.setIcon(make_icon("maximize", fg, disabled_color=dis, size=14))

    def _on_draw_box_toggled(self, checked: bool) -> None:
        self.view.set_draw_box_mode(checked)

    def _on_view_draw_mode_exited(self) -> None:
        if self._btn_draw_box is not None and self._btn_draw_box.isChecked():
            self._btn_draw_box.blockSignals(True)
            self._btn_draw_box.setChecked(False)
            self._btn_draw_box.blockSignals(False)

    def set_draw_box_mode(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._btn_draw_box is not None:
            self._btn_draw_box.setChecked(flag)
        else:
            self.view.set_draw_box_mode(flag)

    def _remove_marker_items(self) -> None:
        for item in self._marker_items:
            try:
                if shiboken6.isValid(item) and item.scene() is self.scene:
                    self.scene.removeItem(item)
            except RuntimeError:
                pass
        self._marker_items.clear()
        self._marker_rect_by_idx.clear()

    def _render_markers(self) -> None:
        self._remove_marker_items()
        pm = self.pixmap_item.pixmap()
        if pm.isNull() or not self._markers:
            return
        pm_rect = self.pixmap_item.boundingRect()
        pw = pm_rect.width()
        ph = pm_rect.height()
        if pw <= 0 or ph <= 0:
            return

        font_sz = max(9, min(20, int(round(min(pw, ph) / 45.0))))
        badge_font = QFont()
        badge_font.setPixelSize(font_sz)
        badge_font.setBold(True)

        for mk in self._markers:
            y1n, x1n, y2n, x2n = mk.bbox
            rx = pm_rect.left() + (x1n / 1000.0) * pw
            ry = pm_rect.top() + (y1n / 1000.0) * ph
            rw = max(2.0, ((x2n - x1n) / 1000.0) * pw)
            rh = max(2.0, ((y2n - y1n) / 1000.0) * ph)

            is_hi = self._highlighted_marker_idx == mk.index
            base_color = _marker_base_color(mk)
            pen_style = Qt.PenStyle.DashLine if mk.source == "manual" else Qt.PenStyle.SolidLine
            pen = QPen(base_color, 3.5 if is_hi else 2.0, pen_style)
            pen.setCosmetic(True)
            fill_alpha = 65 if is_hi else 26
            rect_item = QGraphicsRectItem(QRectF(rx, ry, rw, rh))
            rect_item.setPen(pen)
            rect_item.setBrush(QBrush(QColor(base_color.red(), base_color.green(), base_color.blue(), fill_alpha)))
            rect_item.setZValue(30 if is_hi else 20)
            rect_item.setData(_MARKER_INDEX_DATA_KEY, int(mk.index))
            rect_item.setToolTip(mk.label or f"缺陷 #{mk.index}")
            self.scene.addItem(rect_item)
            self._marker_items.append(rect_item)
            self._marker_rect_by_idx[mk.index] = rect_item

            txt_item = QGraphicsSimpleTextItem(str(mk.index))
            txt_item.setFont(badge_font)
            txt_item.setBrush(QBrush(QColor(255, 255, 255)))
            tb = txt_item.boundingRect()
            pad = 3.0
            bw = max(float(font_sz) + pad, tb.width() + pad * 2.0)
            bh = tb.height() + pad
            bx = max(pm_rect.left(), rx)
            by = max(pm_rect.top(), ry - bh)
            bg_item = QGraphicsRectItem(QRectF(bx, by, bw, bh))
            bg_item.setPen(QPen(Qt.PenStyle.NoPen))
            bg_item.setBrush(QBrush(base_color))
            bg_item.setZValue(31 if is_hi else 21)
            bg_item.setData(_MARKER_INDEX_DATA_KEY, int(mk.index))
            bg_item.setToolTip(mk.label or f"缺陷 #{mk.index}")
            txt_item.setPos(bx + (bw - tb.width()) / 2.0, by + (bh - tb.height()) / 2.0)
            txt_item.setZValue(32 if is_hi else 22)
            txt_item.setData(_MARKER_INDEX_DATA_KEY, int(mk.index))
            self.scene.addItem(bg_item)
            self.scene.addItem(txt_item)
            self._marker_items.append(bg_item)
            self._marker_items.append(txt_item)

    def set_markers(self, markers: Sequence[DefectMarker]) -> None:
        self._markers = list(markers)
        if self._highlighted_marker_idx is not None and not any(
            m.index == self._highlighted_marker_idx for m in self._markers
        ):
            self._highlighted_marker_idx = None
        self._render_markers()

    def clear_markers(self) -> None:
        self._markers.clear()
        self._highlighted_marker_idx = None
        self._remove_marker_items()

    def highlight_marker(self, index: Optional[int], *, zoom_to: bool = False) -> None:
        self._highlighted_marker_idx = index
        self._render_markers()
        if zoom_to and index is not None:
            rect_item = self._marker_rect_by_idx.get(index)
            if rect_item is not None and shiboken6.isValid(rect_item):
                r = rect_item.rect()
                pad_x = max(24.0, r.width() * 0.45)
                pad_y = max(24.0, r.height() * 0.45)
                target = r.adjusted(-pad_x, -pad_y, pad_x, pad_y).intersected(
                    self.pixmap_item.boundingRect()
                )
                if not target.isEmpty():
                    self.view.fitInView(target, Qt.AspectRatioMode.KeepAspectRatio)

    def _set_info_text(self, text: str) -> None:
        self.lbl_info.setText(text)
        self.lbl_info.setToolTip(text)

    def _apply_qimage(self, path: str, rotation_deg: int, qimg: QImage) -> None:
        pm = QPixmap.fromImage(qimg)
        self.pixmap_item.setPixmap(pm)
        self.scene.setSceneRect(pm.rect())
        self._render_markers()
        self.fit_to_view()
        rot_txt = f" | 旋转 {rotation_deg % 360}°" if self._allow_rotate else ""
        self._set_info_text(
            f"{os.path.basename(path)} ({qimg.width()}×{qimg.height()}{rot_txt})"
        )

    def clear(self) -> None:
        self._load_gen += 1
        self._image_path = ""
        self._rotation_deg = 0
        self.view._clear_rubberband()
        self._markers.clear()
        self._highlighted_marker_idx = None
        self._remove_marker_items()
        self.pixmap_item.setPixmap(QPixmap())
        self._set_info_text(self._empty_hint)

    def set_image(self, path: str, rotation_deg: int = 0):
        self._load_gen += 1
        self._image_path = path or ""
        self._rotation_deg = rotation_deg % 360
        if not self._image_path or not os.path.exists(self._image_path):
            self._remove_marker_items()
            self.pixmap_item.setPixmap(QPixmap())
            self._set_info_text(self._empty_hint)
            return

        try:
            pil_img = load_oriented_pil_image(self._image_path, self._rotation_deg, max_side=4096)
            pm = pil_to_qpixmap(pil_img)
            self.pixmap_item.setPixmap(pm)
            self.scene.setSceneRect(pm.rect())
            self._render_markers()
            self.fit_to_view()
            rot_txt = f" | 旋转 {self._rotation_deg}°" if self._allow_rotate else ""
            self._set_info_text(
                f"{os.path.basename(self._image_path)} ({pil_img.width}×{pil_img.height}{rot_txt})"
            )
        except Exception as e:
            self._remove_marker_items()
            self.pixmap_item.setPixmap(QPixmap())
            self._set_info_text(f"加载失败: {e}")

    def set_image_async(self, path: str, rotation_deg: int = 0, max_side: int = 2400) -> None:
        self._load_gen += 1
        gen = self._load_gen
        self._image_path = path or ""
        self._rotation_deg = rotation_deg % 360
        if not self._image_path or not os.path.exists(self._image_path):
            self.pixmap_item.setPixmap(QPixmap())
            self._set_info_text(self._empty_hint)
            return

        cache_key = _make_preview_cache_key(self._image_path, self._rotation_deg, max_side)
        cached = _cache_get(cache_key)
        if cached is not None and not cached.isNull():
            self._apply_qimage(self._image_path, self._rotation_deg, cached)
            return

        self.pixmap_item.setPixmap(QPixmap())
        self._set_info_text("加载预览中...")

        runnable = _PreviewLoadRunnable(
            weakref.ref(self),
            gen=gen,
            path=self._image_path,
            rotation_deg=self._rotation_deg,
            max_side=max_side,
            cache_key=cache_key,
        )
        runnable.signals.loaded.connect(self._on_async_loaded, Qt.ConnectionType.QueuedConnection)
        runnable.signals.failed.connect(self._on_async_failed, Qt.ConnectionType.QueuedConnection)
        runnable.signals.settled.connect(
            lambda _r=runnable: self._release_runnable(_r),
            Qt.ConnectionType.QueuedConnection,
        )
        self._active_runnables.append(runnable)
        _get_preview_pool().start(runnable)

    def _release_runnable(self, runnable: _PreviewLoadRunnable) -> None:
        if runnable in self._active_runnables:
            self._active_runnables.remove(runnable)

    def _on_async_loaded(
        self,
        gen: int,
        cache_key: Optional[Tuple[str, int, int, int, int]],
        path: str,
        rot: int,
        qimg: object,
    ) -> None:
        if not shiboken6.isValid(self) or gen != self._load_gen:
            return
        if not isinstance(qimg, QImage) or qimg.isNull():
            self.pixmap_item.setPixmap(QPixmap())
            self._set_info_text("加载失败: 无效图像数据")
            return
        _cache_put(cache_key, qimg)
        self._apply_qimage(path, rot, qimg)

    def _on_async_failed(self, gen: int, _path: str, err_msg: str) -> None:
        if not shiboken6.isValid(self) or gen != self._load_gen:
            return
        self.pixmap_item.setPixmap(QPixmap())
        self._set_info_text(f"加载失败: {err_msg}")

    def _rotate_by(self, delta: int):
        if not self._image_path:
            return
        self._rotation_deg = (self._rotation_deg + delta) % 360
        self.set_image_async(self._image_path, self._rotation_deg)
        self.rotation_changed.emit(self._rotation_deg)

    def fit_to_view(self):
        if not self.pixmap_item.pixmap().isNull():
            self.view.resetTransform()
            self.view.fitInView(self.pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_to_view()
        QTimer.singleShot(0, self.fit_to_view)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.pixmap_item.pixmap().isNull():
            self.fit_to_view()

    def closeEvent(self, event):
        self._load_gen += 1
        super().closeEvent(event)
