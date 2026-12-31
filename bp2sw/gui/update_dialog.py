"""Qt dialog and background threads for checking, downloading, and applying GitHub Release updates."""

from __future__ import annotations

import webbrowser
from typing import Optional

from PySide6.QtCore import QSize, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..updater import (
    UpdateInfo,
    check_for_updates,
    download_and_prepare_update,
    is_frozen_app,
    launch_updater_script,
)
from ..version import APP_VERSION
from .icons import make_icon
from .styles import ThemePalette, get_theme_palette


class UpdateCheckThread(QThread):
    result_ready = Signal(bool, object, str)  # has_update, UpdateInfo|None, msg

    def __init__(self, http_proxy: str = "", include_prereleases: bool = False, parent=None):
        super().__init__(parent)
        self.http_proxy = http_proxy
        self.include_prereleases = bool(include_prereleases)

    def run(self):
        has_upd, info, msg = check_for_updates(
            APP_VERSION,
            http_proxy=self.http_proxy,
            include_prereleases=self.include_prereleases,
        )
        self.result_ready.emit(has_upd, info, msg)


class UpdateDownloadThread(QThread):
    progress = Signal(int, int, str)  # done_bytes, total_bytes, stage_label
    ready_to_apply = Signal(str, str)  # mode, bat_path
    failed = Signal(str)

    def __init__(self, info: UpdateInfo, http_proxy: str = "", parent=None):
        super().__init__(parent)
        self.info = info
        self.http_proxy = http_proxy

    def run(self):
        try:
            mode, bat_path = download_and_prepare_update(
                self.info,
                progress_cb=lambda d, t, s: self.progress.emit(d, t, s),
                http_proxy=self.http_proxy,
            )
            self.ready_to_apply.emit(mode, bat_path)
        except Exception as e:
            self.failed.emit(str(e))


class UpdateDialog(QDialog):
    """Shows available GitHub Release details and handles 1-click download + restart."""

    restart_requested = Signal()

    def __init__(
        self,
        info: UpdateInfo,
        http_proxy: str = "",
        parent=None,
        palette: Optional[ThemePalette] = None,
    ):
        super().__init__(parent)
        self.info = info
        self.http_proxy = http_proxy
        self._dl_thread: Optional[UpdateDownloadThread] = None
        self._update_launched: bool = False
        pal = palette or get_theme_palette("dark_cad")

        pre_badge = " [预发布测试版]" if info.is_prerelease else ""
        self.setWindowTitle(f"发现新版本 {info.tag_name}{pre_badge} - 自动更新")
        self.resize(560, 400)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        mode_txt = "独立桌面 App（将自动替换程序并重启）" if is_frozen_app() else "本地源码模式（将自动更新代码并重启，保留 .venv 与个人配置）"
        size_mb = f" · 约 {info.asset_size / (1024 * 1024):.1f} MB" if (is_frozen_app() and info.asset_size) else ""

        header = QWidget(self)
        header.setObjectName("updateHeader")
        hv = QVBoxLayout(header)
        hv.setContentsMargins(12, 10, 12, 10)
        hv.setSpacing(4)

        lbl_title = QLabel(f"发现新版本：{info.tag_name}{pre_badge}")
        lbl_title.setObjectName("updateTitle")
        lbl_title.setWordWrap(True)
        hv.addWidget(lbl_title)

        lbl_meta = QLabel(f"当前 v{APP_VERSION} · 发布于 {info.published_at or '最新'}{size_mb} · 更新方式：{mode_txt}")
        lbl_meta.setObjectName("mutedLabel")
        lbl_meta.setWordWrap(True)
        hv.addWidget(lbl_meta)
        v.addWidget(header)

        v.addWidget(QLabel("更新日志 (Release Notes)："))
        self.txt_notes = QPlainTextEdit(info.release_notes)
        self.txt_notes.setReadOnly(True)
        self.txt_notes.setObjectName("codeEditor")
        v.addWidget(self.txt_notes, stretch=1)

        self.lbl_status = QLabel("点击下方按钮即可自动下载、校验并重启应用。")
        self.lbl_status.setObjectName("mutedLabel")
        v.addWidget(self.lbl_status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        v.addWidget(self.progress)

        row = QHBoxLayout()
        self.btn_web = QPushButton("前往 GitHub Releases")
        self.btn_web.setIconSize(QSize(14, 14))
        self.btn_web.setIcon(make_icon("external-link", pal.text_secondary, disabled_color=pal.text_disabled, size=14))
        self.btn_web.clicked.connect(lambda: webbrowser.open(self.info.html_url))
        self.btn_later = QPushButton("稍后提醒")
        self.btn_later.clicked.connect(self.reject)
        self.btn_update = QPushButton("立即自动更新并重启")
        self.btn_update.setObjectName("primaryBtn")
        self.btn_update.setIconSize(QSize(14, 14))
        self.btn_update.setIcon(make_icon("download", "#ffffff", disabled_color=pal.text_disabled, size=14))
        self.btn_update.clicked.connect(self._start_download)

        row.addWidget(self.btn_web)
        row.addStretch()
        row.addWidget(self.btn_later)
        row.addWidget(self.btn_update)
        v.addLayout(row)

    def _start_download(self):
        self.btn_update.setEnabled(False)
        self.btn_later.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.lbl_status.setText("正在连接 GitHub 下载更新包...")

        self._dl_thread = UpdateDownloadThread(self.info, http_proxy=self.http_proxy, parent=self)
        self._dl_thread.progress.connect(self._on_progress)
        self._dl_thread.ready_to_apply.connect(self._on_ready)
        self._dl_thread.failed.connect(self._on_failed)
        self._dl_thread.start()

    def _on_progress(self, done: int, total: int, stage: str):
        if total > 0:
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 100)
            pct = min(100, int(done * 100 / total))
            self.progress.setValue(pct)
            if total > 1000:
                self.lbl_status.setText(f"{stage} ({done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB · {pct}%)")
            else:
                self.lbl_status.setText(stage)
        else:
            if self.progress.maximum() != 0:
                self.progress.setRange(0, 0)
            self.lbl_status.setText(f"{stage} (已下载 {done / (1024 * 1024):.1f} MB)")

    def _on_ready(self, _mode: str, bat_path: str):
        self.lbl_status.setText("更新包校验完成，正在关闭当前窗口并自动启动新版本...")
        if self._dl_thread is not None and self._dl_thread.isRunning():
            self._dl_thread.wait(2000)
        try:
            launch_updater_script(bat_path)
        except Exception as exc:
            self._on_failed(f"无法启动自动更新脚本：{exc}")
            return
        self._update_launched = True
        self.accept()
        self.restart_requested.emit()

    def reject(self):
        if self._dl_thread is not None and self._dl_thread.isRunning():
            QMessageBox.information(self, "正在下载更新", "更新包仍在下载校验中，请等待完成后再关闭窗口。")
            return
        super().reject()

    def closeEvent(self, event):
        if self._dl_thread is not None and self._dl_thread.isRunning():
            QMessageBox.information(self, "正在下载更新", "更新包仍在下载校验中，请等待完成后再关闭窗口。")
            event.ignore()
            return
        super().closeEvent(event)

    def _on_failed(self, err: str):
        self.btn_update.setEnabled(True)
        self.btn_later.setEnabled(True)
        self.progress.setVisible(False)
        self.lbl_status.setText(f"自动更新失败：{err}")
        QMessageBox.warning(self, "自动更新失败", f"{err}\n\n你也可以点击【前往 GitHub Releases】手动下载最新版本。")
