"""Dialog for cross-platform Remote SolidWorks modeling client/server control."""

from __future__ import annotations

import dataclasses
import ipaddress
import re
import secrets
import shlex
import socket
import sys
from typing import Any, Callable, Dict, Iterable, Optional, Set

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtGui import QStandardItemModel
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import SW_EXECUTION_MODES, AppConfig
from ..sw_remote import (
    DEFAULT_SERVER_PORT,
    RemoteSWClient,
    RemoteSWModelingServer,
    encode_pairing_payload,
    get_local_lan_ip,
    is_loopback_host,
    parse_pairing_payload,
    validate_remote_url,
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
_RETIRED_CLIENT_PROBE_THREADS: Set[QThread] = set()


def _retire_client_probe_thread(th: QThread) -> None:
    """Detach parent and retire a still-running probe QThread until finished."""
    th.setParent(None)
    if th.isRunning():
        _RETIRED_CLIENT_PROBE_THREADS.add(th)

        def _cleanup(_t: QThread = th) -> None:
            _RETIRED_CLIENT_PROBE_THREADS.discard(_t)
            _t.deleteLater()

        th.finished.connect(_cleanup)
    else:
        th.deleteLater()


class _ClientHealthProbeThread(QThread):
    """Background worker calling RemoteSWClient.check_health_detailed without blocking UI."""

    result_ready = Signal(bool, str, dict)

    def __init__(self, cfg: AppConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._cfg = dataclasses.replace(cfg)

    def run(self) -> None:
        ok, msg, telemetry = RemoteSWClient(self._cfg).check_health_detailed(timeout=8.0)
        self.result_ready.emit(ok, msg, telemetry)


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
    """Dual-tab control center for remote SolidWorks client pairing and local server hosting."""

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
        config_getter: Optional[Callable[[], AppConfig]] = None,
        config_applier: Optional[Callable[[Dict[str, Any]], None]] = None,
        platform: Optional[str] = None,
    ) -> None:
        super().__init__(parent)
        self._server_getter = server_getter
        self._server_setter = server_setter
        self._config_getter = config_getter
        self._config_applier = config_applier
        self._target_platform = sys.platform if platform is None else platform
        self._is_win_host = self._target_platform == "win32"
        self._palette = palette or get_theme_palette(theme)
        self._probe_thread: Optional[_ClientHealthProbeThread] = None

        self.setWindowTitle("远程 SolidWorks 建模中心")
        self.setMinimumWidth(590)
        self.resize(650, 520)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        self.mode_tabs = QTabWidget()
        root.addWidget(self.mode_tabs, stretch=1)

        # ---- Tab 0: Client Connection ----
        client_tab = QWidget()
        client_layout = QVBoxLayout(client_tab)
        client_layout.setSpacing(10)

        client_intro_text = (
            "配置连接局域网或 Tailscale / ZeroTier 组网的 Windows SolidWorks 建模机，实现跨平台远程 3D 建模与 2D 出图。"
        )
        if not self._is_win_host:
            client_intro_text += "\n当前系统非 Windows，不支持本机 SolidWorks COM，已禁用【本机 SolidWorks】选项。"
        self.lbl_client_banner = QLabel(client_intro_text)
        self.lbl_client_banner.setObjectName("tipBanner")
        self.lbl_client_banner.setWordWrap(True)
        client_layout.addWidget(self.lbl_client_banner)

        grp_client = QGroupBox("客户端连接配置")
        c_form = QFormLayout(grp_client)
        c_form.setHorizontalSpacing(10)
        c_form.setVerticalSpacing(8)

        self.cb_client_mode = QComboBox()
        for mode_key, mode_label in SW_EXECUTION_MODES.items():
            self.cb_client_mode.addItem(mode_label, mode_key)
        if not self._is_win_host:
            model = self.cb_client_mode.model()
            local_idx = self.cb_client_mode.findData("local")
            if isinstance(model, QStandardItemModel) and local_idx >= 0:
                item = model.item(local_idx)
                if item is not None:
                    item.setEnabled(False)
                    item.setToolTip("仅 Windows 平台支持本机 SolidWorks COM")
        c_form.addRow("执行模式:", self.cb_client_mode)

        self.ed_client_url = QLineEdit()
        self.ed_client_url.setPlaceholderText("例如：http://192.168.1.100:8765")
        c_form.addRow("建模机地址:", self.ed_client_url)

        ctok_row = QHBoxLayout()
        self.ed_client_token = QLineEdit()
        self.ed_client_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_client_token.setPlaceholderText("与 Windows 建模机服务端一致的 Bearer Token")
        self.btn_toggle_client_token = QPushButton("显示")
        self.btn_toggle_client_token.setCheckable(True)
        self.btn_toggle_client_token.setFixedWidth(56)
        self.btn_toggle_client_token.toggled.connect(
            lambda checked: self.ed_client_token.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        ctok_row.addWidget(self.ed_client_token, stretch=1)
        ctok_row.addWidget(self.btn_toggle_client_token)
        c_form.addRow("访问密钥 (Token):", ctok_row)

        self.sp_client_timeout = QSpinBox()
        self.sp_client_timeout.setRange(30, 3600)
        self.sp_client_timeout.setSingleStep(30)
        self.sp_client_timeout.setSuffix(" s")
        self.sp_client_timeout.setValue(600)
        c_form.addRow("任务超时:", self.sp_client_timeout)

        client_layout.addWidget(grp_client)

        c_action_row = QHBoxLayout()
        self.btn_paste_pairing = QPushButton("粘贴配对配置")
        self.btn_paste_pairing.clicked.connect(self._paste_pairing_config)
        self.btn_test_client = QPushButton("测试连通性")
        self.btn_test_client.clicked.connect(self._test_client_connection)
        self.btn_apply_client = QPushButton("保存并应用")
        self.btn_apply_client.setObjectName("primaryBtn")
        self.btn_apply_client.clicked.connect(self._apply_client_config)
        c_action_row.addWidget(self.btn_paste_pairing)
        c_action_row.addWidget(self.btn_test_client)
        c_action_row.addStretch()
        c_action_row.addWidget(self.btn_apply_client)
        client_layout.addLayout(c_action_row)

        grp_client_status = QGroupBox("远程连通性状态")
        cst_layout = QVBoxLayout(grp_client_status)
        self.lbl_client_status = QLabel("尚未测试远程建模机连通性。")
        self.lbl_client_status.setWordWrap(True)
        cst_layout.addWidget(self.lbl_client_status)
        client_layout.addWidget(grp_client_status)
        client_layout.addStretch(1)

        self.mode_tabs.addTab(client_tab, "连接远程 SW 建模机 (客户端)")

        # ---- Tab 1: Local Windows Server ----
        server_tab = QWidget()
        server_layout = QVBoxLayout(server_tab)
        server_layout.setSpacing(10)

        intro_text = (
            "将本机作为局域网 SolidWorks 建模服务器，供未安装 SW 的办公电脑通过 HTTP 提交 3D 建模与 2D 出图任务。\n"
            "关闭本窗口不会停止已启动的服务；点击【停止服务】或退出主程序时会自动停止。"
        )
        if not self._is_win_host:
            intro_text = (
                "当前系统非 Windows，无法在本机托管 SolidWorks COM 服务端。\n"
                "请在安装了 SolidWorks 的 Windows 主机上运行 scripts\\start_sw_server.ps1，"
                "或执行：python main.py --sw-server --host 0.0.0.0 --port 8765 --headless"
            )
        intro = QLabel(intro_text)
        intro.setObjectName("tipBanner")
        intro.setWordWrap(True)
        server_layout.addWidget(intro)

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

        server_layout.addWidget(grp_cfg)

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
        self.btn_copy_pairing = QPushButton("复制客户端配对配置")
        self.btn_copy_pairing.clicked.connect(self._copy_pairing_config)
        self.btn_copy_cli = QPushButton("复制命令行启动指令")
        self.btn_copy_cli.clicked.connect(self._copy_cli_command)
        copy_row.addWidget(self.btn_copy_token)
        copy_row.addWidget(self.btn_copy_pairing)
        copy_row.addWidget(self.btn_copy_cli)
        copy_row.addStretch()
        conn_form.addRow("快捷复制:", copy_row)

        server_layout.addWidget(grp_conn)

        grp_status = QGroupBox("运行状态")
        st_layout = QVBoxLayout(grp_status)
        st_layout.setSpacing(6)
        self.lbl_status = QLabel("状态：未启动")
        self.lbl_counts = QLabel("队列：0 | 运行中：0 | 已完成：0 | 失败：0")
        st_layout.addWidget(self.lbl_status)
        st_layout.addWidget(self.lbl_counts)
        server_layout.addWidget(grp_status)

        srv_ctrl_row = QHBoxLayout()
        self.btn_toggle_server = QPushButton("启动服务")
        self.btn_toggle_server.setObjectName("primaryBtn")
        self.btn_toggle_server.setMinimumWidth(120)
        self.btn_toggle_server.clicked.connect(self._toggle_server)
        srv_ctrl_row.addWidget(self.btn_toggle_server)
        srv_ctrl_row.addStretch()
        server_layout.addLayout(srv_ctrl_row)

        self.mode_tabs.addTab(server_tab, "本机 SW 建模机服务 (Windows 服务端)")

        # Bottom Close button row
        bottom_row = QHBoxLayout()
        bottom_row.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        buttons.rejected.connect(self.reject)
        bottom_row.addWidget(buttons)
        root.addLayout(bottom_row)

        # Populate client fields from config_getter if provided
        current_cfg = self._config_getter() if self._config_getter is not None else None
        if current_cfg is not None:
            m_idx = self.cb_client_mode.findData(current_cfg.sw_execution_mode)
            if m_idx >= 0 and (self._is_win_host or current_cfg.sw_execution_mode != "local"):
                self.cb_client_mode.setCurrentIndex(m_idx)
            elif not self._is_win_host:
                fallback_key = "remote" if current_cfg.sw_remote_url else "disabled"
                f_idx = self.cb_client_mode.findData(fallback_key)
                if f_idx >= 0:
                    self.cb_client_mode.setCurrentIndex(f_idx)
            self.ed_client_url.setText(current_cfg.sw_remote_url)
            self.ed_client_token.setText(current_cfg.sw_remote_token)
            self.sp_client_timeout.setValue(max(30, min(3600, int(current_cfg.sw_remote_timeout_sec or 600))))
        elif not self._is_win_host:
            f_idx = self.cb_client_mode.findData("remote")
            if f_idx >= 0:
                self.cb_client_mode.setCurrentIndex(f_idx)

        # Default active tab selection
        if (not self._is_win_host) or (current_cfg is not None and current_cfg.sw_execution_mode == "remote"):
            self.mode_tabs.setCurrentIndex(0)
        else:
            self.mode_tabs.setCurrentIndex(1)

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
        self.finished.connect(self._on_dialog_finished)

    def _on_dialog_finished(self) -> None:
        self._timer.stop()
        self._detach_probe_thread()

    def _detach_probe_thread(self) -> None:
        th = self._probe_thread
        if th is None:
            return
        self._probe_thread = None
        try:
            th.result_ready.disconnect(self._on_client_probe_done)
        except (TypeError, RuntimeError):
            pass
        _retire_client_probe_thread(th)

    def _paste_pairing_config(self) -> None:
        cb = QApplication.clipboard()
        raw_text = cb.text().strip() if cb is not None else ""
        parsed: Optional[tuple[str, str]] = None
        if raw_text:
            try:
                parsed = parse_pairing_payload(raw_text)
            except ValueError:
                parsed = None
        if parsed is None:
            entered, accepted = QInputDialog.getText(
                self,
                "粘贴配对配置",
                "请粘贴 Windows 建模机复制的 JSON 或 bp2sw://remote?... 配对配置：",
            )
            if not accepted:
                return
            try:
                parsed = parse_pairing_payload(entered)
            except ValueError as exc:
                self.lbl_client_status.setText(f"配对配置无效：{exc}")
                QMessageBox.warning(self, "配对配置无效", str(exc))
                return

        url, token = parsed
        self.ed_client_url.setText(url)
        self.ed_client_token.setText(token)
        r_idx = self.cb_client_mode.findData("remote")
        if r_idx >= 0:
            self.cb_client_mode.setCurrentIndex(r_idx)
        self.lbl_client_status.setText(f"已导入配对配置：{url}（请点击【测试连通性】或【保存并应用】）")

    def _build_client_probe_config(self) -> AppConfig:
        norm_url = validate_remote_url(self.ed_client_url.text().strip(), require_non_empty=True)
        token = self.ed_client_token.text().strip()
        timeout_sec = int(self.sp_client_timeout.value())
        base = self._config_getter() if self._config_getter is not None else AppConfig()
        return dataclasses.replace(
            base,
            sw_execution_mode="remote",
            sw_remote_url=norm_url,
            sw_remote_token=token,
            sw_remote_timeout_sec=timeout_sec,
        )

    def _test_client_connection(self) -> None:
        if self._probe_thread is not None and self._probe_thread.isRunning():
            return
        try:
            probe_cfg = self._build_client_probe_config()
        except ValueError as exc:
            self.lbl_client_status.setText(f"地址校验失败：{exc}")
            QMessageBox.warning(self, "地址无效", str(exc))
            self.ed_client_url.setFocus()
            return

        self.btn_test_client.setEnabled(False)
        self.btn_test_client.setText("测试中...")
        self.lbl_client_status.setText(f"正在检测 {probe_cfg.sw_remote_url} ...")
        th = _ClientHealthProbeThread(probe_cfg, self)
        self._probe_thread = th
        th.result_ready.connect(self._on_client_probe_done)
        th.start()

    def _on_client_probe_done(self, ok: bool, msg: str, telemetry: Dict[str, Any]) -> None:
        th = self._probe_thread
        self._probe_thread = None
        if th is not None:
            _retire_client_probe_thread(th)
        self.btn_test_client.setEnabled(True)
        self.btn_test_client.setText("测试连通性")
        latency = telemetry.get("latency_ms")
        lat_txt = f"{latency:.1f} ms" if isinstance(latency, (int, float)) else "-"
        if ok:
            host = str(telemetry.get("hostname") or "-")
            sw_state = "已连接" if telemetry.get("sw_connected") else "待按需连接"
            queued = telemetry.get("queued_count", 0)
            running = telemetry.get("running_count", 0)
            parallel = telemetry.get("parallel", 1)
            self.lbl_client_status.setText(
                f"连通正常 | 延迟：{lat_txt} | 主机：{host} | SW：{sw_state} | "
                f"队列：{queued} | 运行中：{running}/{parallel}"
            )
        else:
            self.lbl_client_status.setText(f"连接失败（耗时 {lat_txt}）：{msg}")

    def _apply_client_config(self) -> None:
        mode = str(self.cb_client_mode.currentData() or "disabled")
        if not self._is_win_host and mode == "local":
            QMessageBox.warning(self, "不支持本机模式", "当前系统非 Windows，仅支持远程建模机或免 SW 模式。")
            return
        raw_url = self.ed_client_url.text().strip()
        try:
            if mode == "remote":
                norm_url = validate_remote_url(raw_url, require_non_empty=True)
            else:
                norm_url = validate_remote_url(raw_url, require_non_empty=False)
        except ValueError as exc:
            self.lbl_client_status.setText(f"保存失败：{exc}")
            QMessageBox.warning(self, "地址无效", str(exc))
            self.ed_client_url.setFocus()
            return

        payload: Dict[str, Any] = {
            "sw_execution_mode": mode,
            "sw_remote_url": norm_url,
            "sw_remote_token": self.ed_client_token.text().strip(),
            "sw_remote_timeout_sec": int(self.sp_client_timeout.value()),
        }
        self.ed_client_url.setText(norm_url)
        if self._config_applier is None:
            self.lbl_client_status.setText("当前上下文未绑定配置保存回调，参数仅在窗口内有效。")
            return
        self._config_applier(payload)
        mode_label = SW_EXECUTION_MODES.get(mode, mode)
        self.lbl_client_status.setText(f"已保存并应用：{mode_label}" + (f" ({norm_url})" if norm_url else ""))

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

    def _copy_pairing_config(self) -> None:
        srv = self._server_getter()
        token_val = srv.token if (srv is not None and srv.is_running) else self.ed_token.text().strip()
        try:
            payload = encode_pairing_payload(self._effective_display_url(), token_val)
        except ValueError as exc:
            QMessageBox.warning(self, "配对配置生成失败", str(exc))
            return
        self._copy_text(payload, "客户端配对配置")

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
        if not self._is_win_host:
            QMessageBox.warning(self, "不支持本机服务", "仅 Windows 主机可启动本机 SolidWorks 建模服务。")
            return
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

        headless = self.chk_headless.isChecked()
        parallel = int(self.sp_parallel.value())
        if parallel > 1 and not headless:
            QMessageBox.warning(
                self,
                "并发模式提示",
                "非无头交互模式不支持多实例并发隔离，已自动将并发参数调整为 1。",
            )
            parallel = 1
            self.sp_parallel.setValue(1)

        new_srv = RemoteSWModelingServer(
            host=host,
            port=port,
            token=token,
            headless=headless,
            parallel=parallel,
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
        self.btn_toggle_server.setEnabled(self._is_win_host or running)

        if running and srv is not None:
            snap = srv.status_snapshot()
            sw_msg = str(snap.get("sw_message") or "")
            auth_txt = "Bearer 认证已启用" if snap.get("token_required") else "未启用认证"
            parallel_val = snap.get("parallel", 1)
            self.lbl_status.setText(f"状态：运行中 ({auth_txt}, 并发={parallel_val}) | {sw_msg}")
            self.lbl_counts.setText(
                f"队列：{snap.get('queued_jobs', 0)} | "
                f"运行中：{snap.get('running_jobs', 0)} | "
                f"已完成：{snap.get('completed_jobs', 0)} | "
                f"失败：{snap.get('failed_jobs', 0)}"
            )
            self.btn_toggle_server.setText("停止服务")
            self._set_toggle_button_style("dangerBtn")
        else:
            if self._is_win_host:
                self.lbl_status.setText("状态：未启动")
            else:
                self.lbl_status.setText("状态：当前系统非 Windows，仅支持远程客户端模式")
            self.lbl_counts.setText("队列：0 | 运行中：0 | 已完成：0 | 失败：0")
            self.btn_toggle_server.setText("启动服务")
            self._set_toggle_button_style("primaryBtn")

    def closeEvent(self, event) -> None:
        self._on_dialog_finished()
        super().closeEvent(event)
