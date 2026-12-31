"""Dialog for running an in-process LAN Remote SolidWorks Modeling Server."""

from __future__ import annotations

import ipaddress
import re
import secrets
import shlex
import socket
import sys
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from ..sw_remote import (
    DEFAULT_SERVER_PORT,
    RemoteSWModelingServer,
    get_local_lan_ip,
    is_loopback_host,
)
from .styles import ThemePalette, get_theme_palette

_RFC1918_NETWORKS = (
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
)
_FILTERED_LAN_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),  # RFC 2544 benchmark / TUN fake-ip (Clash/Mihomo)
)
_SAFE_CLI_ARG_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def choose_suggested_lan_ip(candidates: Iterable[str]) -> str:
    """Pick the best LAN IPv4 address, filtering TUN/fake-ip, loopback, APIPA, and reserved ranges."""
    first_routable: Optional[str] = None
    for raw in candidates:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            addr = ipaddress.ip_address(text)
        except ValueError:
            continue
        if not isinstance(addr, ipaddress.IPv4Address):
            continue
        if (
            addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or any(addr in net for net in _FILTERED_LAN_NETWORKS)
        ):
            continue
        if any(addr in net for net in _RFC1918_NETWORKS):
            return str(addr)
        if first_routable is None:
            first_routable = str(addr)
    return first_routable or "127.0.0.1"


def _detect_suggested_lan_ip() -> str:
    """Collect local IPv4 candidates without outbound traffic and select the best LAN IP."""
    candidates: list[str] = [get_local_lan_ip()]
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            sockaddr = info[4]
            if sockaddr and isinstance(sockaddr[0], str):
                candidates.append(sockaddr[0])
    except OSError:
        pass
    return choose_suggested_lan_ip(candidates)


def quote_cli_arg(value: str, *, platform: Optional[str] = None) -> str:
    """Safely quote a CLI argument for PowerShell (win32) or POSIX shells."""
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("CLI argument must not contain newline or NUL characters")
    if value and _SAFE_CLI_ARG_RE.fullmatch(value):
        return value
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        return "'" + value.replace("'", "''") + "'"
    return shlex.quote(value)


def format_sw_server_cli_command(
    *,
    executable: str,
    host: str,
    port: int,
    headless: bool,
    parallel: int,
    token: str,
    platform: Optional[str] = None,
) -> str:
    """Format a shell-safe CLI command string to launch RemoteSWModelingServer."""
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        exe_part = f"& '{executable.replace(chr(39), chr(39) * 2)}'"
    else:
        exe_part = shlex.quote(executable)
    parts = [
        exe_part,
        "main.py",
        "--sw-server",
        "--host",
        quote_cli_arg(host, platform=target_platform),
        "--port",
        str(int(port)),
    ]
    if headless:
        parts.append("--headless")
    if int(parallel) > 1:
        parts.extend(["--parallel", str(int(parallel))])
    clean_token = str(token or "").strip()
    if clean_token:
        parts.extend(["--token", quote_cli_arg(clean_token, platform=target_platform)])
    return " ".join(parts)


class SWRemoteServerDialog(QDialog):
    """GUI controller for starting, monitoring, and stopping a RemoteSWModelingServer."""

    def __init__(
        self,
        *,
        server_getter: Callable[[], Optional[RemoteSWModelingServer]],
        server_setter: Callable[[Optional[RemoteSWModelingServer]], None],
        default_headless: bool = True,
        default_parallel: int = 1,
        theme: str = "dark_cad",
        parent=None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._server_getter = server_getter
        self._server_setter = server_setter
        self._palette = palette or get_theme_palette(theme)

        self.setWindowTitle("本机 SolidWorks 建模机服务 (局域网派发)")
        self.setMinimumWidth(560)
        self.resize(620, 470)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            "将本机作为局域网 SolidWorks 建模服务器，供未安装 SW 的办公电脑通过 HTTP 提交 3D 建模与 2D 出图任务。\n"
            "关闭本窗口不会停止已启动的服务；点击【停止服务】或退出主程序时会自动停止。"
        )
        intro.setObjectName("tipBanner")
        intro.setWordWrap(True)
        root.addWidget(intro)

        grp_cfg = QGroupBox("服务配置")
        form = QFormLayout(grp_cfg)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)

        self.cb_host = QComboBox()
        self.cb_host.addItem("0.0.0.0 (局域网所有网卡)", "0.0.0.0")
        self.cb_host.addItem("127.0.0.1 (仅本机回环)", "127.0.0.1")
        form.addRow("监听地址:", self.cb_host)

        self.sp_port = QSpinBox()
        self.sp_port.setRange(1024, 65535)
        self.sp_port.setValue(DEFAULT_SERVER_PORT)
        form.addRow("监听端口:", self.sp_port)

        token_row = QHBoxLayout()
        self.ed_token = QLineEdit()
        self.ed_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_token.setPlaceholderText("留空且绑定局域网地址时将自动生成安全密钥")
        self.btn_toggle_token = QPushButton("显示")
        self.btn_toggle_token.setCheckable(True)
        self.btn_toggle_token.setFixedWidth(56)
        self.btn_toggle_token.toggled.connect(
            lambda checked: self.ed_token.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        self.btn_regen_token = QPushButton("重新生成")
        self.btn_regen_token.setFixedWidth(76)
        self.btn_regen_token.clicked.connect(self._regenerate_token)
        token_row.addWidget(self.ed_token, stretch=1)
        token_row.addWidget(self.btn_toggle_token)
        token_row.addWidget(self.btn_regen_token)
        form.addRow("访问密钥 (Token):", token_row)

        self.chk_headless = QCheckBox("以无头静默模式运行 SolidWorks")
        self.chk_headless.setChecked(bool(default_headless))
        form.addRow("", self.chk_headless)

        self.sp_parallel = QSpinBox()
        self.sp_parallel.setRange(1, 4)
        self.sp_parallel.setValue(max(1, min(4, int(default_parallel))))
        form.addRow("SW 并发参数:", self.sp_parallel)

        root.addWidget(grp_cfg)

        grp_conn = QGroupBox("客户端接入信息")
        conn_form = QFormLayout(grp_conn)
        conn_form.setHorizontalSpacing(10)
        conn_form.setVerticalSpacing(8)

        url_row = QHBoxLayout()
        self.ed_url = QLineEdit()
        self.ed_url.setReadOnly(True)
        self.btn_copy_url = QPushButton("复制地址")
        self.btn_copy_url.setFixedWidth(84)
        self.btn_copy_url.clicked.connect(self._copy_url)
        url_row.addWidget(self.ed_url, stretch=1)
        url_row.addWidget(self.btn_copy_url)
        conn_form.addRow("远程连接地址:", url_row)

        copy_row = QHBoxLayout()
        self.btn_copy_token = QPushButton("复制密钥")
        self.btn_copy_token.clicked.connect(self._copy_token)
        self.btn_copy_cli = QPushButton("复制命令行启动指令")
        self.btn_copy_cli.clicked.connect(self._copy_cli_command)
        copy_row.addWidget(self.btn_copy_token)
        copy_row.addWidget(self.btn_copy_cli)
        copy_row.addStretch()
        conn_form.addRow("快捷复制:", copy_row)

        root.addWidget(grp_conn)

        grp_status = QGroupBox("运行状态")
        st_layout = QVBoxLayout(grp_status)
        st_layout.setSpacing(6)
        self.lbl_status = QLabel("状态：未启动")
        self.lbl_counts = QLabel("队列：0 | 运行中：0 | 已完成：0 | 失败：0")
        st_layout.addWidget(self.lbl_status)
        st_layout.addWidget(self.lbl_counts)
        root.addWidget(grp_status)

        ctrl_row = QHBoxLayout()
        self.btn_toggle_server = QPushButton("启动服务")
        self.btn_toggle_server.setObjectName("primaryBtn")
        self.btn_toggle_server.setMinimumWidth(120)
        self.btn_toggle_server.clicked.connect(self._toggle_server)
        ctrl_row.addWidget(self.btn_toggle_server)
        ctrl_row.addStretch()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        buttons.rejected.connect(self.reject)
        ctrl_row.addWidget(buttons)
        root.addLayout(ctrl_row)

        existing = self._server_getter()
        if existing is not None and existing.is_running:
            snap = existing.status_snapshot()
            h_idx = self.cb_host.findData(snap.get("host", "0.0.0.0"))
            if h_idx >= 0:
                self.cb_host.setCurrentIndex(h_idx)
            self.sp_port.setValue(int(snap.get("port", DEFAULT_SERVER_PORT)))
            self.ed_token.setText(existing.token)
            self.chk_headless.setChecked(bool(existing.headless))
            self.sp_parallel.setValue(int(existing.parallel))
        else:
            self.ed_token.setText(secrets.token_urlsafe(18))

        self.cb_host.currentIndexChanged.connect(self._refresh_preview_url)
        self.sp_port.valueChanged.connect(self._refresh_preview_url)

        self._refresh_status()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start()
        self.finished.connect(self._timer.stop)

    def _effective_display_url(self) -> str:
        srv = self._server_getter()
        if srv is not None and srv.is_running:
            snap = srv.status_snapshot()
            bind_host = str(snap.get("host") or "127.0.0.1")
            port = int(snap.get("port") or self.sp_port.value())
        else:
            bind_host = str(self.cb_host.currentData() or "0.0.0.0")
            port = int(self.sp_port.value())
        shown_host = _detect_suggested_lan_ip() if bind_host in ("0.0.0.0", "::") else bind_host
        return f"http://{shown_host}:{port}"

    def _refresh_preview_url(self) -> None:
        self.ed_url.setText(self._effective_display_url())

    def _regenerate_token(self) -> None:
        srv = self._server_getter()
        if srv is not None and srv.is_running:
            QMessageBox.information(self, "提示", "服务运行期间不可修改密钥，请先停止服务。")
            return
        self.ed_token.setText(secrets.token_urlsafe(18))

    def _copy_text(self, text: str, label: str) -> None:
        if not text:
            QMessageBox.warning(self, "提示", f"当前没有可复制的{label}。")
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            QMessageBox.information(self, "已复制", f"已将{label}复制到剪贴板。")

    def _copy_url(self) -> None:
        self._copy_text(self.ed_url.text().strip(), "远程连接地址")

    def _copy_token(self) -> None:
        srv = self._server_getter()
        token_val = srv.token if (srv is not None and srv.is_running) else self.ed_token.text().strip()
        self._copy_text(token_val, "访问密钥")

    def _copy_cli_command(self) -> None:
        host = str(self.cb_host.currentData() or "0.0.0.0")
        port = int(self.sp_port.value())
        parallel = int(self.sp_parallel.value())
        token_val = self.ed_token.text().strip()
        try:
            cmd = format_sw_server_cli_command(
                executable=sys.executable,
                host=host,
                port=port,
                headless=self.chk_headless.isChecked(),
                parallel=parallel,
                token=token_val,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "提示", f"命令行启动指令包含非法控制字符：{exc}")
            return
        self._copy_text(cmd, "命令行启动指令")

    def _toggle_server(self) -> None:
        srv = self._server_getter()
        if srv is not None and srv.is_running:
            srv.stop(timeout=5.0)
            self._server_setter(None)
            self._refresh_status()
            return

        host = str(self.cb_host.currentData() or "0.0.0.0")
        port = int(self.sp_port.value())
        token = self.ed_token.text().strip()
        if not token and not is_loopback_host(host):
            token = secrets.token_urlsafe(18)
            self.ed_token.setText(token)

        new_srv = RemoteSWModelingServer(
            host=host,
            port=port,
            token=token,
            headless=self.chk_headless.isChecked(),
            parallel=int(self.sp_parallel.value()),
        )
        try:
            _bhost, bport, eff_token = new_srv.start_in_background()
        except OSError as exc:
            QMessageBox.critical(self, "启动失败", f"无法在 {host}:{port} 启动建模机服务：\n{exc}")
            return
        if eff_token and eff_token != self.ed_token.text().strip():
            self.ed_token.setText(eff_token)
        self.sp_port.setValue(bport)
        self._server_setter(new_srv)
        self._refresh_status()

    def _set_toggle_button_style(self, object_name: str) -> None:
        if self.btn_toggle_server.objectName() == object_name:
            return
        self.btn_toggle_server.setObjectName(object_name)
        style = self.btn_toggle_server.style()
        if style is not None:
            style.unpolish(self.btn_toggle_server)
            style.polish(self.btn_toggle_server)
        self.btn_toggle_server.update()

    def _refresh_status(self) -> None:
        self._refresh_preview_url()
        srv = self._server_getter()
        running = srv is not None and srv.is_running
        self.cb_host.setEnabled(not running)
        self.sp_port.setEnabled(not running)
        self.ed_token.setReadOnly(running)
        self.btn_regen_token.setEnabled(not running)
        self.chk_headless.setEnabled(not running)
        self.sp_parallel.setEnabled(not running)

        if running and srv is not None:
            snap = srv.status_snapshot()
            sw_msg = str(snap.get("sw_message") or "")
            auth_txt = "Bearer 认证已启用" if snap.get("token_required") else "未启用认证"
            self.lbl_status.setText(f"状态：运行中 ({auth_txt}) | {sw_msg}")
            self.lbl_counts.setText(
                f"队列：{snap.get('queued_jobs', 0)} | "
                f"运行中：{snap.get('running_jobs', 0)} | "
                f"已完成：{snap.get('completed_jobs', 0)} | "
                f"失败：{snap.get('failed_jobs', 0)}"
            )
            self.btn_toggle_server.setText("停止服务")
            self._set_toggle_button_style("dangerBtn")
        else:
            self.lbl_status.setText("状态：未启动")
            self.lbl_counts.setText("队列：0 | 运行中：0 | 已完成：0 | 失败：0")
            self.btn_toggle_server.setText("启动服务")
            self._set_toggle_button_style("primaryBtn")

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)
