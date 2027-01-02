"""PySide6 dual-source auto-update dialog and background workers for MfgQuote Studio."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Callable, Dict, Optional

import shiboken6
from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from mfg_quote import __version__
from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.updater import (
    DEFAULT_UPDATE_RELAY_URL,
    GITHUB_RELEASES_URL,
    QuoteUpdateInfo,
    UpdateCancelledError,
    check_for_updates,
    detect_macos_app_bundle,
    download_and_verify_update,
    is_frozen_quote_app,
    normalize_relay_url,
    normalize_version,
    prepare_and_launch_macos_update,
    prepare_and_launch_windows_update,
)

logger = logging.getLogger(__name__)

_SOURCE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("自动（Con01 优先，失败回退 GitHub）", "auto"),
    ("仅 Con01 更新源", "relay"),
    ("仅 GitHub Releases", "github"),
)

# Keeps parentless QThread instances alive if wait() times out during shutdown,
# preventing Qt6 abort ("QThread: Destroyed while thread '' is still running").
_RETAINED_WORKERS: set[QThread] = set()


def retire_update_worker(
    worker: Optional[QThread],
    *,
    wait_ms: int = 5000,
    disconnect_signals: tuple[Any, ...] = (),
) -> None:
    """Disconnect UI signals, cancel/wait on a parentless QThread, or retain until finished."""
    if worker is None or not shiboken6.isValid(worker):
        return
    for sig in disconnect_signals:
        try:
            sig.disconnect()
        except (RuntimeError, TypeError):
            pass
    cancel_fn = getattr(worker, "request_cancel", None)
    if callable(cancel_fn):
        cancel_fn()
    worker.requestInterruption()
    if not worker.isRunning() or worker.wait(wait_ms):
        if shiboken6.isValid(worker):
            worker.deleteLater()
        return

    _RETAINED_WORKERS.add(worker)

    def _on_retained_finished(w: QThread = worker) -> None:
        _RETAINED_WORKERS.discard(w)
        if shiboken6.isValid(w):
            w.deleteLater()

    worker.finished.connect(_on_retained_finished)
    if not worker.isRunning():
        _on_retained_finished()


def _format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB")
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} GB"


class UpdateCheckWorker(QThread):
    """Non-blocking background worker checking Con01 relay / GitHub Releases."""

    finished_result = Signal(dict)
    failed = Signal(str)

    def __init__(
        self,
        *,
        current_version: str = __version__,
        source: str = "auto",
        relay_url: str = DEFAULT_UPDATE_RELAY_URL,
        include_prereleases: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._current_version = current_version
        self._source = source
        self._relay_url = relay_url
        self._include_prereleases = include_prereleases

    def run(self) -> None:
        try:
            res = check_for_updates(
                self._current_version,
                source=self._source,
                relay_url=self._relay_url,
                include_prereleases=self._include_prereleases,
            )
            self.finished_result.emit(res)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class UpdateDownloadWorker(QThread):
    """Non-blocking background worker downloading and SHA-256 verifying an update archive."""

    progress = Signal(int, int, str)
    finished_ok = Signal(str)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(
        self,
        info: QuoteUpdateInfo,
        dest_dir: Path,
        *,
        source: str = "auto",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._info = info
        self._dest_dir = Path(dest_dir)
        self._source = source
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        """Signal the download/verification loop to abort cleanly."""
        self._cancel_event.set()

    def run(self) -> None:
        try:
            out_path = download_and_verify_update(
                self._info,
                self._dest_dir,
                source=self._source,
                progress_cb=lambda done, total, msg: self.progress.emit(int(done), int(total), str(msg)),
                cancel_event=self._cancel_event,
            )
            self.finished_ok.emit(str(out_path))
        except UpdateCancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class UpdateDialog(QDialog):
    """Dual-source software update dialog for MfgQuote Studio."""

    def __init__(
        self,
        *,
        current_version: str = __version__,
        update_source: str = "auto",
        update_relay_url: str = DEFAULT_UPDATE_RELAY_URL,
        auto_check_updates: bool = True,
        include_prereleases: bool = False,
        ignored_update_version: str = "",
        initial_result: Optional[Dict[str, Any]] = None,
        on_prefs_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
        palette: Optional[ThemePalette] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("软件更新 — MfgQuote Studio")
        self.resize(620, 520)
        self.setMinimumSize(520, 440)

        self._current_version = normalize_version(current_version)
        self._update_source = update_source if update_source in ("auto", "relay", "github") else "auto"
        try:
            self._update_relay_url = normalize_relay_url(update_relay_url)
        except ValueError:
            self._update_relay_url = DEFAULT_UPDATE_RELAY_URL
        self._auto_check_updates = bool(auto_check_updates)
        self._include_prereleases = bool(include_prereleases)
        self._ignored_update_version = str(ignored_update_version or "").strip()
        self._on_prefs_changed = on_prefs_changed
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")

        self._latest_info: Optional[QuoteUpdateInfo] = None
        self._last_result: Optional[Dict[str, Any]] = initial_result
        self._check_worker: Optional[UpdateCheckWorker] = None
        self._download_worker: Optional[UpdateDownloadWorker] = None
        self._loading_controls = True
        self._closing = False

        self._build_ui()
        self._loading_controls = False
        self.apply_theme(self._palette)

        if initial_result is not None:
            self._apply_check_result(initial_result)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header card: version summary + source badge
        header_card = QFrame(self)
        header_card.setObjectName("cardFrame")
        hc_layout = QHBoxLayout(header_card)
        hc_layout.setContentsMargins(12, 10, 12, 10)
        hc_layout.setSpacing(10)

        ver_col = QVBoxLayout()
        ver_col.setSpacing(4)
        self.lbl_current_version = QLabel(f"当前版本：v{self._current_version}")
        f_title = QFont(self.lbl_current_version.font())
        f_title.setPointSize(max(11, f_title.pointSize() + 1))
        f_title.setBold(True)
        self.lbl_current_version.setFont(f_title)
        ver_col.addWidget(self.lbl_current_version)

        self.lbl_latest_version = QLabel("最新版本：尚未检查")
        ver_col.addWidget(self.lbl_latest_version)
        hc_layout.addLayout(ver_col, 1)

        self.lbl_source_badge = QLabel("未检查")
        self.lbl_source_badge.setObjectName("statusBadge")
        self.lbl_source_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_source_badge.setMinimumWidth(120)
        self.lbl_source_badge.setContentsMargins(8, 4, 8, 4)
        hc_layout.addWidget(self.lbl_source_badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(header_card)

        # Source settings form
        settings_form = QFormLayout()
        settings_form.setContentsMargins(2, 2, 2, 2)
        settings_form.setSpacing(8)

        self.cmb_source = QComboBox(self)
        for label, key in _SOURCE_OPTIONS:
            self.cmb_source.addItem(label, key)
        idx = self.cmb_source.findData(self._update_source)
        self.cmb_source.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmb_source.currentIndexChanged.connect(self._on_setting_changed)
        settings_form.addRow("更新源：", self.cmb_source)

        self.edit_relay_url = QLineEdit(self._update_relay_url, self)
        self.edit_relay_url.setPlaceholderText(DEFAULT_UPDATE_RELAY_URL)
        self.edit_relay_url.editingFinished.connect(self._on_relay_url_edited)
        settings_form.addRow("Con01 地址：", self.edit_relay_url)

        cb_row = QHBoxLayout()
        cb_row.setSpacing(16)
        self.chk_auto_check = QCheckBox("启动时自动检查更新", self)
        self.chk_auto_check.setChecked(self._auto_check_updates)
        self.chk_auto_check.toggled.connect(self._on_setting_changed)
        cb_row.addWidget(self.chk_auto_check)

        self.chk_prerelease = QCheckBox("接收测试版 (Pre-release)", self)
        self.chk_prerelease.setChecked(self._include_prereleases)
        self.chk_prerelease.toggled.connect(self._on_setting_changed)
        cb_row.addWidget(self.chk_prerelease)
        cb_row.addStretch(1)
        settings_form.addRow("", cb_row)
        root.addLayout(settings_form)

        # Status & release notes
        self.lbl_status = QLabel("点击「立即检查」获取最新版本信息。")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.lbl_notes_title = QLabel("更新说明：")
        root.addWidget(self.lbl_notes_title)

        self.txt_notes = QPlainTextEdit(self)
        self.txt_notes.setReadOnly(True)
        self.txt_notes.setPlaceholderText("暂无更新说明。")
        root.addWidget(self.txt_notes, 1)

        # Progress bar
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        root.addWidget(self.progress_bar)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_check = QPushButton("立即检查", self)
        self.btn_check.clicked.connect(self.start_check)
        btn_row.addWidget(self.btn_check)

        self.btn_download = QPushButton("立即下载并更新", self)
        self.btn_download.setObjectName("primaryBtn")
        self.btn_download.setEnabled(False)
        self.btn_download.clicked.connect(self._on_download_clicked)
        btn_row.addWidget(self.btn_download)

        self.btn_ignore = QPushButton("忽略此版本", self)
        self.btn_ignore.setEnabled(False)
        self.btn_ignore.clicked.connect(self._on_ignore_clicked)
        btn_row.addWidget(self.btn_ignore)

        btn_row.addStretch(1)

        self.btn_open_browser = QPushButton("在浏览器中打开发布页", self)
        self.btn_open_browser.clicked.connect(self._on_open_release_page)
        btn_row.addWidget(self.btn_open_browser)

        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.close)
        btn_row.addWidget(self.btn_close)
        root.addLayout(btn_row)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.lbl_source_badge.setStyleSheet(
            f"QLabel#statusBadge {{"
            f" background-color: {palette.surface_alt_bg};"
            f" border: 1px solid {palette.border_strong};"
            f" border-radius: 4px;"
            f" color: {palette.info_text};"
            f" font-weight: bold;"
            f" padding: 3px 8px;"
            f"}}"
        )

    def current_prefs(self) -> Dict[str, Any]:
        return {
            "update_source": self._update_source,
            "update_relay_url": self._update_relay_url,
            "auto_check_updates": self._auto_check_updates,
            "include_prereleases": self._include_prereleases,
            "ignored_update_version": self._ignored_update_version,
        }

    def _emit_prefs(self) -> None:
        if self._loading_controls:
            return
        if self._on_prefs_changed is not None:
            self._on_prefs_changed(self.current_prefs())

    def _on_relay_url_edited(self) -> None:
        if self._loading_controls:
            return
        raw = self.edit_relay_url.text().strip()
        try:
            normalized = normalize_relay_url(raw)
        except ValueError as exc:
            self.lbl_status.setText(f"Con01 地址无效，已恢复为默认值：{exc}")
            normalized = DEFAULT_UPDATE_RELAY_URL
        self._update_relay_url = normalized
        self.edit_relay_url.setText(normalized)
        self._emit_prefs()

    def _on_setting_changed(self) -> None:
        if self._loading_controls:
            return
        data = self.cmb_source.currentData()
        self._update_source = str(data) if data in ("auto", "relay", "github") else "auto"
        self._auto_check_updates = bool(self.chk_auto_check.isChecked())
        self._include_prereleases = bool(self.chk_prerelease.isChecked())
        self._emit_prefs()

    def _set_source_badge(self, source_used: str, fallback_used: bool = False) -> None:
        if source_used == "relay":
            self.lbl_source_badge.setText("Con01 加速源")
        elif source_used == "github":
            text = "GitHub Releases (回退)" if fallback_used else "GitHub Releases"
            self.lbl_source_badge.setText(text)
        else:
            self.lbl_source_badge.setText("未检查")

    def start_check(self) -> None:
        """Launch a non-blocking update check against the selected source."""
        if self._check_worker is not None and shiboken6.isValid(self._check_worker) and self._check_worker.isRunning():
            return
        if self._download_worker is not None and shiboken6.isValid(self._download_worker) and self._download_worker.isRunning():
            return
        self._on_relay_url_edited()

        self.btn_check.setEnabled(False)
        self.btn_download.setEnabled(False)
        self.btn_ignore.setEnabled(False)
        self.lbl_status.setText("正在检查更新...")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)

        worker = UpdateCheckWorker(
            current_version=self._current_version,
            source=self._update_source,
            relay_url=self._update_relay_url,
            include_prereleases=self._include_prereleases,
            parent=None,
        )
        worker.finished_result.connect(self._on_check_finished)
        worker.failed.connect(self._on_check_failed)
        self._check_worker = worker
        worker.start()

    def _on_check_finished(self, result: Dict[str, Any]) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self.btn_check.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self._last_result = result
        self._apply_check_result(result)

    def _on_check_failed(self, err_msg: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self.btn_check.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.lbl_status.setText(f"检查更新失败：{err_msg}")
        self._set_source_badge("")

    def _apply_check_result(self, result: Dict[str, Any]) -> None:
        ok = bool(result.get("ok", False))
        has_update = bool(result.get("has_update", False))
        source_used = str(result.get("source_used") or "")
        fallback_used = bool(result.get("fallback_used", False))
        message = str(result.get("message") or "")
        latest = result.get("latest")
        if not isinstance(latest, QuoteUpdateInfo):
            latest = None

        self._latest_info = latest
        self._set_source_badge(source_used if ok else "", fallback_used=fallback_used)
        self.lbl_status.setText(message or ("检查完成。" if ok else "检查失败。"))

        if latest is None:
            self.lbl_latest_version.setText("最新版本：--")
            self.txt_notes.setPlainText("")
            self.btn_download.setEnabled(False)
            self.btn_ignore.setEnabled(False)
            return

        pre_tag = " [Pre-release]" if latest.is_prerelease else ""
        size_str = f"  ({_format_bytes(latest.asset_size)})" if latest.asset_size > 0 else ""
        self.lbl_latest_version.setText(f"最新版本：v{latest.version}{pre_tag}{size_str}")
        notes = latest.release_notes.strip() or "此版本未附带发布说明。"
        self.txt_notes.setPlainText(notes)

        self.btn_download.setEnabled(ok and has_update)
        is_ignored = bool(
            self._ignored_update_version
            and normalize_version(self._ignored_update_version) == normalize_version(latest.version)
        )
        self.btn_ignore.setEnabled(ok and has_update and not is_ignored)
        if is_ignored and has_update:
            self.btn_ignore.setText("已忽略此版本")
        else:
            self.btn_ignore.setText("忽略此版本")

    def _on_ignore_clicked(self) -> None:
        if self._latest_info is None:
            return
        self._ignored_update_version = normalize_version(self._latest_info.version)
        self.btn_ignore.setEnabled(False)
        self.btn_ignore.setText("已忽略此版本")
        self.lbl_status.setText(f"已忽略版本 v{self._ignored_update_version}，后续启动将不再提示此版本。")
        self._emit_prefs()

    def _on_open_release_page(self) -> None:
        url_str = self._latest_info.html_url if (self._latest_info and self._latest_info.html_url) else GITHUB_RELEASES_URL
        QDesktopServices.openUrl(QUrl(url_str))

    def _on_download_clicked(self) -> None:
        if self._latest_info is None:
            return
        if self._download_worker is not None and shiboken6.isValid(self._download_worker) and self._download_worker.isRunning():
            self._download_worker.request_cancel()
            self.btn_download.setEnabled(False)
            self.lbl_status.setText("正在取消下载...")
            return

        dest_dir = Path(tempfile.gettempdir()) / "mfg_quote_updates"
        self.btn_check.setEnabled(False)
        self.btn_ignore.setEnabled(False)
        self.btn_download.setText("取消下载")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.lbl_status.setText(f"准备下载 {self._latest_info.asset_name} ...")

        worker = UpdateDownloadWorker(
            self._latest_info,
            dest_dir,
            source=self._update_source,
            parent=None,
        )
        worker.progress.connect(self._on_download_progress)
        worker.finished_ok.connect(self._on_download_finished)
        worker.cancelled.connect(self._on_download_cancelled)
        worker.failed.connect(self._on_download_failed)
        self._download_worker = worker
        worker.start()

    def _on_download_progress(self, done: int, total: int, msg: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self.lbl_status.setText(msg)
        if total > 0:
            pct = max(0, min(100, int(done * 100 / total)))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
        else:
            self.progress_bar.setRange(0, 0)

    def _reset_download_controls(self) -> None:
        self.btn_check.setEnabled(True)
        self.btn_download.setText("立即下载并更新")
        self.btn_download.setEnabled(self._latest_info is not None)
        self.progress_bar.setRange(0, 100)

    def _on_download_cancelled(self) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self._reset_download_controls()
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.lbl_status.setText("已取消更新包下载。")

    def _on_download_failed(self, err_msg: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self._reset_download_controls()
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.lbl_status.setText(f"下载或校验失败：{err_msg}")
        QMessageBox.critical(self, "更新失败", f"下载或 SHA-256 校验失败：\n{err_msg}")

    def _on_download_finished(self, zip_path_str: str) -> None:
        if self._closing or not shiboken6.isValid(self):
            return
        self._reset_download_controls()
        self.progress_bar.setValue(100)
        zip_path = Path(zip_path_str)

        if not is_frozen_quote_app():
            self.lbl_status.setText(f"开发模式：更新包已下载并通过 SHA-256 校验：{zip_path}")
            QMessageBox.information(
                self,
                "更新包已下载（开发模式）",
                f"更新包已下载并通过 SHA-256 完整性校验：\n{zip_path}\n\n"
                "当前为源码运行环境，不会自动覆盖本地工作区。",
            )
            return

        reply = QMessageBox.question(
            self,
            "安装更新并重启",
            f"更新包 {zip_path.name} 已下载并通过 SHA-256 完整性校验。\n"
            "是否立即退出程序并完成更新安装？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.lbl_status.setText(f"更新包已就绪（未安装）：{zip_path}")
            return

        try:
            host_pid = os.getpid()
            if sys.platform == "darwin":
                bundle = detect_macos_app_bundle()
                if bundle is None:
                    raise RuntimeError("未能识别当前运行的 macOS .app 应用包路径。")
                prepare_and_launch_macos_update(
                    zip_path,
                    target_app_bundle=bundle,
                    host_pid=host_pid,
                    launch=True,
                )
            elif sys.platform in ("win32", "cygwin"):
                app_dir = Path(sys.executable).resolve().parent
                prepare_and_launch_windows_update(
                    zip_path,
                    target_app_dir=app_dir,
                    host_pid=host_pid,
                    launch=True,
                )
            else:
                raise RuntimeError(f"当前平台 ({sys.platform}) 暂不支持自动原地更新，请手动解压：{zip_path}")
        except Exception as exc:
            logger.exception("Failed to launch auto-updater script")
            QMessageBox.critical(self, "无法启动更新程序", f"准备更新安装脚本失败：\n{exc}")
            return

        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _shutdown_workers(self) -> None:
        self._closing = True
        dl_worker = self._download_worker
        self._download_worker = None
        if dl_worker is not None and shiboken6.isValid(dl_worker):
            retire_update_worker(
                dl_worker,
                wait_ms=5000,
                disconnect_signals=(
                    dl_worker.progress,
                    dl_worker.finished_ok,
                    dl_worker.cancelled,
                    dl_worker.failed,
                ),
            )
        chk_worker = self._check_worker
        self._check_worker = None
        if chk_worker is not None and shiboken6.isValid(chk_worker):
            retire_update_worker(
                chk_worker,
                wait_ms=5000,
                disconnect_signals=(
                    chk_worker.finished_result,
                    chk_worker.failed,
                ),
            )

    def reject(self) -> None:
        self._shutdown_workers()
        super().reject()

    def closeEvent(self, event) -> None:
        self._shutdown_workers()
        super().closeEvent(event)
