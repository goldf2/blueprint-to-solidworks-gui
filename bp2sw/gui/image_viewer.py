"""Interactive zoomable, pannable, rotatable blueprint & preview image viewer."""

from __future__ import annotations

import os
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..image_utils import load_oriented_pil_image


def pil_to_qpixmap(pil_img) -> QPixmap:
    rgb = pil_img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())


class _ZoomGraphicsView(QGraphicsView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setBackgroundBrush(Qt.GlobalColor.darkGray)
        self.setStyleSheet("QGraphicsView { background-color: #18202c; border: 1px solid #263244; border-radius: 6px; }")

    def wheelEvent(self, event: QWheelEvent):
        factor = 1.18 if event.angleDelta().y() > 0 else 1.0 / 1.18
        self.scale(factor, factor)


class ImageViewerWidget(QWidget):
    """Reusable image preview widget with zoom/pan and optional 90°/180° rotation controls."""

    rotation_changed = Signal(int)

    def __init__(self, allow_rotate: bool = False, empty_hint: str = "暂无图片", parent=None):
        super().__init__(parent)
        self._allow_rotate = allow_rotate
        self._empty_hint = empty_hint
        self._image_path: str = ""
        self._rotation_deg: int = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        self.lbl_info = QLabel(empty_hint)
        self.lbl_info.setStyleSheet("color: #94a3b8; font-size: 12px;")
        bar.addWidget(self.lbl_info, stretch=1)

        if allow_rotate:
            btn_ccw = QPushButton("↺ 左旋90°")
            btn_cw = QPushButton("↻ 右旋90°")
            btn_180 = QPushButton("⇅ 180°")
            btn_ccw.clicked.connect(lambda: self._rotate_by(270))
            btn_cw.clicked.connect(lambda: self._rotate_by(90))
            btn_180.clicked.connect(lambda: self._rotate_by(180))
            for b in (btn_ccw, btn_cw, btn_180):
                b.setFixedHeight(28)
                bar.addWidget(b)

        btn_fit = QPushButton("适应窗口")
        btn_fit.setFixedHeight(28)
        btn_fit.clicked.connect(self.fit_to_view)
        bar.addWidget(btn_fit)
        layout.addLayout(bar)

        self.scene = QGraphicsScene(self)
        self.pixmap_item = QGraphicsPixmapItem()
        self.scene.addItem(self.pixmap_item)

        self.view = _ZoomGraphicsView(self)
        self.view.setScene(self.scene)
        layout.addWidget(self.view, stretch=1)

    def set_image(self, path: str, rotation_deg: int = 0):
        self._image_path = path or ""
        self._rotation_deg = rotation_deg % 360
        if not self._image_path or not os.path.exists(self._image_path):
            self.pixmap_item.setPixmap(QPixmap())
            self.lbl_info.setText(self._empty_hint)
            return

        try:
            pil_img = load_oriented_pil_image(self._image_path, self._rotation_deg)
            pm = pil_to_qpixmap(pil_img)
            self.pixmap_item.setPixmap(pm)
            self.scene.setSceneRect(pm.rect())
            self.fit_to_view()
            rot_txt = f" | 旋转 {self._rotation_deg}°" if self._allow_rotate else ""
            self.lbl_info.setText(
                f"{os.path.basename(self._image_path)} ({pil_img.width}×{pil_img.height}{rot_txt})"
            )
        except Exception as e:
            self.pixmap_item.setPixmap(QPixmap())
            self.lbl_info.setText(f"加载失败: {e}")

    def _rotate_by(self, delta: int):
        if not self._image_path:
            return
        self._rotation_deg = (self._rotation_deg + delta) % 360
        self.set_image(self._image_path, self._rotation_deg)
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
