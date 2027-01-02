"""Stdlib cloud relay client, HttpRelayTransport, and outbound Windows node worker."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import logging
import os
import platform as _platform
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from bp2sw.config import AppConfig
from bp2sw.schemas import BlueprintSpec
from bp2sw.sw_engine import CustomScriptExecutionError, sanitize_filename
from bp2sw.sw_remote import (
    ARTIFACT_ROLES,
    MAX_REQUEST_BYTES,
    MAX_ZIP_RESPONSE_BYTES,
    SERVER_PROTOCOL_VERSION,
    _atomic_write_bytes,
    _call_engine_build,
    _call_engine_connect,
    _call_engine_reannotate,
    _decode_strict_b64,
    _NoRedirectHandler,
    _resolve_output_subdirs,
    _safe_shutdown_engine,
    _sanitize_export_options,
    _validate_no_control_chars,
    validate_remote_url,
    validate_safe_basename,
)
from bp2sw.version import APP_VERSION

from .relay_interface import AbstractRelayTransport

logger = logging.getLogger(__name__)

DEFAULT_RELAY_URL: str = "https://sw.oaktechz.com"
DEFAULT_SW_SERVER_RELAY_CONFIG_PATH: Path = Path.home() / ".bp2sw_sw_server_relay.json"
_NODE_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_NODE_ID_VALID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")

RunnerFn = Callable[
    [str, Dict[str, Any], Callable[[str], None], threading.Event],
    Tuple[Dict[str, Any], Optional[bytes]],
]
StatusProviderFn = Callable[[], Dict[str, Any]]


class RelayHTTPError(RuntimeError):
    """HTTP error raised by relay client calls without leaking secrets."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = int(status_code)
        super().__init__(message)


def generate_default_node_id(hostname: str = "") -> str:
    """Create a stable-formatted node_id satisfying ^[A-Za-z0-9._-]{4,64}$."""
    raw_host = (hostname or socket.gethostname() or "node").strip()
    cleaned = _NODE_ID_SAFE_RE.sub("-", raw_host).strip("-._")[:36] or "node"
    suffix = secrets.token_hex(3)
    node_id = f"sw-{cleaned}-{suffix}"[:64]
    return node_id


def validate_node_id(node_id: str) -> str:
    cleaned = str(node_id or "").strip()
    if not _NODE_ID_VALID_RE.fullmatch(cleaned):
        raise ValueError("Invalid node_id: expected 4-64 chars of [A-Za-z0-9._-]")
    return cleaned


def load_relay_session(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load cached relay session JSON; returns empty dict if absent or unreadable."""
    target = Path(path) if path is not None else DEFAULT_SW_SERVER_RELAY_CONFIG_PATH
    if not target.is_file() or target.is_symlink():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_relay_session_atomic(data: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Atomically write cached relay session JSON with 0600 permissions."""
    target = Path(path) if path is not None else DEFAULT_SW_SERVER_RELAY_CONFIG_PATH
    if target.is_symlink():
        raise ValueError("Refusing to overwrite symlink relay config file")
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
        return target
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _sanitize_error_text(text: str, secret_token: str) -> str:
    cleaned = str(text or "")
    if secret_token and len(secret_token) >= 6:
        cleaned = cleaned.replace(secret_token, "***")
    return cleaned


class CloudRelayClient:
    """Stdlib HTTP client for Casdoor login, account info, and relay node discovery."""

    def __init__(self, relay_url: str, access_token: str = "") -> None:
        _validate_no_control_chars(str(relay_url or ""), "中继服务地址")
        self.relay_url = validate_remote_url(relay_url, require_non_empty=True)
        raw_token = str(access_token or "")
        _validate_no_control_chars(raw_token, "访问令牌")
        self.access_token = raw_token.strip()
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _headers(
        self,
        *,
        content_type: Optional[str] = None,
        require_auth: bool = False,
    ) -> Dict[str, str]:
        hdrs: Dict[str, str] = {}
        if content_type:
            hdrs["Content-Type"] = content_type
        if self.access_token:
            hdrs["Authorization"] = f"Bearer {self.access_token}"
        elif require_auth:
            raise RelayHTTPError(401, "缺少有效的访问令牌，请先登录")
        return hdrs

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        timeout: float = 15.0,
        max_bytes: int = MAX_REQUEST_BYTES,
        require_auth: bool = False,
    ) -> Tuple[int, bytes]:
        url = f"{self.relay_url}{path}"
        headers = self._headers(content_type=content_type, require_auth=require_auth)
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=max(0.5, float(timeout))) as resp:
                status = int(getattr(resp, "status", 200))
                if status == 204:
                    return 204, b""
                chunks: List[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RelayHTTPError(413, "中继服务响应体超过安全上限")
                    chunks.append(chunk)
                return status, b"".join(chunks)
        except urllib.error.HTTPError as exc:
            err_msg = ""
            try:
                raw = exc.read(4096)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and parsed.get("error"):
                    err_msg = str(parsed["error"])
            except Exception:
                err_msg = ""
            detail = _sanitize_error_text(err_msg or str(exc.reason) or f"HTTP {exc.code}", self.access_token)
            raise RelayHTTPError(int(exc.code), f"中继请求失败 (HTTP {exc.code}): {detail}") from None
        except urllib.error.URLError as exc:
            reason = _sanitize_error_text(str(exc.reason), self.access_token)
            raise RuntimeError(f"无法连接云端中继服务 ({self.relay_url}): {reason}") from None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        require_auth: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        ctype = "application/json; charset=utf-8" if payload is not None else None
        status, raw = self._request_raw(
            method,
            path,
            body=body,
            content_type=ctype,
            timeout=timeout,
            require_auth=require_auth,
        )
        if status == 204 or not raw:
            return status, {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("云端中继服务返回了无效的 JSON 响应") from exc
        if not isinstance(data, dict):
            raise RuntimeError("云端中继服务返回了非对象 JSON 响应")
        return status, data

    def start_login(
        self,
        device_name: str = "",
        platform: str = "",
        role: str = "client",
        *,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        _st, data = self._request_json(
            "POST",
            "/auth/v1/login/start",
            payload={
                "device_name": str(device_name or socket.gethostname()),
                "platform": str(platform or _platform.system().lower()),
                "role": str(role or "client"),
            },
            timeout=timeout,
        )
        return data

    def poll_login(
        self,
        login_id: str,
        poll_secret: str,
        *,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        _st, data = self._request_json(
            "POST",
            "/auth/v1/login/poll",
            payload={"login_id": str(login_id), "poll_secret": str(poll_secret)},
            timeout=timeout,
        )
        return data

    def get_me(self, *, timeout: float = 15.0) -> Dict[str, Any]:
        _st, data = self._request_json("GET", "/auth/v1/me", timeout=timeout, require_auth=True)
        return data

    def logout(self, *, timeout: float = 10.0) -> Dict[str, Any]:
        _st, data = self._request_json("POST", "/auth/v1/logout", payload={}, timeout=timeout, require_auth=True)
        return data

    def list_nodes(self, *, timeout: float = 15.0) -> List[Dict[str, Any]]:
        _st, data = self._request_json("GET", "/relay/v1/nodes", timeout=timeout, require_auth=True)
        raw_nodes = data.get("nodes")
        if not isinstance(raw_nodes, list):
            return []
        return [dict(item) for item in raw_nodes if isinstance(item, dict)]

    def probe_node_health(self, node_id: str, timeout: float = 8.0) -> Tuple[bool, str, Dict[str, Any]]:
        clean_id = validate_node_id(node_id)
        t0 = time.perf_counter()
        try:
            _st, data = self._request_json(
                "GET",
                f"/relay/v1/nodes/{urllib.parse.quote(clean_id, safe='')}/api/v1/health",
                timeout=timeout,
                require_auth=True,
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return False, str(exc), {"latency_ms": latency_ms}
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if not data.get("ok"):
            return False, str(data.get("sw_message") or "node unhealthy"), {"latency_ms": latency_ms}
        telemetry: Dict[str, Any] = dict(data)
        telemetry["latency_ms"] = latency_ms
        display = str(data.get("display_name") or data.get("hostname") or clean_id)
        sw_state = "SW已连接" if data.get("sw_connected") else "SW待按需连接"
        busy = "忙碌" if data.get("busy") else "空闲"
        return True, f"云端节点: {display} ({sw_state}, {busy})", telemetry


class HttpRelayTransport(AbstractRelayTransport):
    """Outbound HTTPS transport connecting a Windows modeling node to sw_relay."""

    def __init__(
        self,
        relay_url: str,
        access_token: str,
        node_id: str,
        *,
        display_name: str = "",
        hostname: str = "",
        platform: str = "",
        app_version: str = APP_VERSION,
        protocol_version: str = SERVER_PROTOCOL_VERSION,
        parallel: int = 1,
        capabilities: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.client = CloudRelayClient(relay_url, access_token)
        self.node_id = validate_node_id(node_id)
        self.hostname = str(hostname or socket.gethostname()).strip()
        self.display_name = str(display_name or self.hostname or self.node_id).strip()
        self.platform = str(platform or _platform.system().lower()).strip()
        self.app_version = str(app_version or APP_VERSION).strip()
        self.protocol_version = str(protocol_version or SERVER_PROTOCOL_VERSION).strip()
        self.parallel = max(1, int(parallel or 1))
        self.capabilities: Dict[str, Any] = dict(capabilities or {"stl_preview": True, "relay_ready": True})
        self._node_path = f"/relay/v1/nodes/{urllib.parse.quote(self.node_id, safe='')}"

    def connect(self) -> None:
        self.client._request_json(
            "POST",
            "/relay/v1/nodes/register",
            payload={
                "node_id": self.node_id,
                "hostname": self.hostname,
                "display_name": self.display_name,
                "platform": self.platform,
                "app_version": self.app_version,
                "protocol_version": self.protocol_version,
                "parallel": self.parallel,
                "capabilities": self.capabilities,
            },
            timeout=15.0,
            require_auth=True,
        )

    def heartbeat(self, status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hostname": self.hostname,
            "display_name": self.display_name,
            "app_version": self.app_version,
            "protocol_version": self.protocol_version,
            "parallel": self.parallel,
            "capabilities": self.capabilities,
        }
        if isinstance(status, dict):
            for key in ("sw_connected", "sw_message", "running_jobs", "queued_jobs", "parallel"):
                if key in status:
                    payload[key] = status[key]
        _st, data = self.client._request_json(
            "POST",
            f"{self._node_path}/heartbeat",
            payload=payload,
            timeout=10.0,
            require_auth=True,
        )
        return data

    def poll_next_job(self, timeout_sec: float = 15.0) -> Optional[Dict[str, Any]]:
        eff_timeout = max(0.5, float(timeout_sec))
        status, data = self.client._request_json(
            "POST",
            f"{self._node_path}/poll",
            payload={"timeout_sec": eff_timeout},
            timeout=eff_timeout + 10.0,
            require_auth=True,
        )
        if status == 204 or not data:
            return None
        return data

    def send_progress(self, job_id: str, logs: List[str], status: str = "running") -> bool:
        _st, data = self.client._request_json(
            "POST",
            f"{self._node_path}/jobs/{urllib.parse.quote(job_id, safe='')}/progress",
            payload={"logs": [str(x) for x in logs], "status": status},
            timeout=10.0,
            require_auth=True,
        )
        return bool(data.get("cancel_requested", False))

    def report_progress(self, job_id: str, logs: List[str], status: str = "running") -> None:
        self.send_progress(job_id, logs, status=status)

    def upload_result(
        self,
        job_id: str,
        result: Dict[str, Any],
        artifacts_zip: Optional[bytes] = None,
    ) -> None:
        quoted_job = urllib.parse.quote(job_id, safe="")
        if artifacts_zip is not None:
            if len(artifacts_zip) > MAX_ZIP_RESPONSE_BYTES:
                raise RuntimeError("artifacts.zip exceeds maximum upload limit")
            self.client._request_raw(
                "PUT",
                f"{self._node_path}/jobs/{quoted_job}/artifacts.zip",
                body=artifacts_zip,
                content_type="application/zip",
                timeout=120.0,
                require_auth=True,
            )
        self.client._request_json(
            "POST",
            f"{self._node_path}/jobs/{quoted_job}/complete",
            payload={"result": result},
            timeout=20.0,
            require_auth=True,
        )

    def report_failure(
        self,
        job_id: str,
        error: str,
        error_type: str = "",
        logs: Optional[List[str]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "error": str(error or "任务执行失败"),
            "error_type": str(error_type or ""),
        }
        if logs:
            payload["logs"] = [str(x) for x in logs]
        self.client._request_json(
            "POST",
            f"{self._node_path}/jobs/{urllib.parse.quote(job_id, safe='')}/fail",
            payload=payload,
            timeout=15.0,
            require_auth=True,
        )

    def mark_offline(self) -> None:
        self.client._request_json(
            "POST",
            f"{self._node_path}/offline",
            payload={},
            timeout=5.0,
            require_auth=True,
        )

    def close(self) -> None:
        try:
            self.mark_offline()
        except Exception:
            pass


def _pack_artifacts_zip(artifacts: Dict[str, Tuple[str, Path]]) -> bytes:
    manifest: Dict[str, str] = {}
    buf = io.BytesIO()
    used_names: set[str] = {"manifest.json"}
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for role, (safe_name, file_path) in artifacts.items():
            if not file_path.is_file():
                continue
            arc_name = validate_safe_basename(safe_name)
            if arc_name in used_names:
                stem = Path(arc_name).stem
                suffix = Path(arc_name).suffix
                arc_name = f"{role}_{stem}{suffix}"
            used_names.add(arc_name)
            zf.write(file_path, arcname=arc_name)
            manifest[role] = arc_name
        zf.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    return buf.getvalue()


def execute_build_with_engine(
    payload: Dict[str, Any],
    *,
    base_cfg: AppConfig,
    headless: bool,
    engine_runner: Callable[
        [AppConfig, Callable[[Any], Tuple[Dict[str, Any], bytes]]],
        Tuple[Dict[str, Any], bytes],
    ],
    log_cb: Callable[[str], None],
    cancel_event: threading.Event,
) -> Tuple[Dict[str, Any], bytes]:
    """Validate a relay build payload, run it via engine_runner, and pack artifacts.zip."""
    raw_spec = payload.get("spec")
    if not isinstance(raw_spec, dict):
        raise ValueError("缺少有效的 spec 对象")
    spec = BlueprintSpec.model_validate(raw_spec)
    custom_script = payload.get("custom_script") or ""
    if not isinstance(custom_script, str):
        raise ValueError("custom_script 必须是字符串")
    repair_mode = str(payload.get("repair_mode") or "rebuild_3d").strip()
    if repair_mode not in ("rebuild_3d", "reannotate_2d"):
        raise ValueError(f"不支持的 repair_mode: {repair_mode}")
    preview_tag = str(payload.get("preview_tag") or "").strip()
    if preview_tag:
        preview_tag = sanitize_filename(preview_tag)[:16]
    export_options = _sanitize_export_options(payload.get("export_options"))

    source_dxf_name = payload.get("source_dxf_name") or ""
    source_dxf_b64 = payload.get("source_dxf_b64") or ""
    dxf_bytes: Optional[bytes] = None
    if source_dxf_name or source_dxf_b64:
        if not (source_dxf_name and source_dxf_b64):
            raise ValueError("source_dxf_name 与 source_dxf_b64 必须同时提供")
        source_dxf_name = validate_safe_basename(str(source_dxf_name))
        dxf_bytes = _decode_strict_b64(source_dxf_b64, "source_dxf_b64")

    existing_part_name = payload.get("existing_part_name") or ""
    existing_part_b64 = payload.get("existing_part_b64") or ""
    part_bytes: Optional[bytes] = None
    if existing_part_name or existing_part_b64:
        if not (existing_part_name and existing_part_b64):
            raise ValueError("existing_part_name 与 existing_part_b64 必须同时提供")
        existing_part_name = validate_safe_basename(str(existing_part_name))
        part_bytes = _decode_strict_b64(existing_part_b64, "existing_part_b64")

    temp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_relay_build_"))
    try:
        inputs_dir = temp_dir / "inputs"
        out_dir = temp_dir / "out"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        dxf_path_str = ""
        if dxf_bytes is not None:
            dxf_file = inputs_dir / source_dxf_name
            _atomic_write_bytes(dxf_file, dxf_bytes)
            dxf_path_str = str(dxf_file)
        part_path_str = ""
        if part_bytes is not None:
            part_file = inputs_dir / existing_part_name
            _atomic_write_bytes(part_file, part_bytes)
            part_path_str = str(part_file)

        cfg_overrides: Dict[str, Any] = {
            "output_dir": str(out_dir),
            "parts_output_dir": "",
            "drawings_output_dir": "",
            "sw_headless_mode": headless,
        }
        cfg_overrides.update(export_options)
        job_cfg = dataclasses.replace(base_cfg, **cfg_overrides)

        def _guarded_log(msg: str) -> None:
            log_cb(str(msg))
            if cancel_event.is_set():
                raise RuntimeError("建模任务已被用户取消。")

        def _run_with_engine(engine: Any) -> Tuple[Dict[str, Any], bytes]:
            ok, conn_msg = _call_engine_connect(engine)
            if not ok:
                raise RuntimeError(f"远程 SolidWorks 连接失败: {conn_msg}")

            if cancel_event.is_set():
                raise RuntimeError("建模任务已被用户取消。")

            if repair_mode == "reannotate_2d" and part_path_str and os.path.isfile(part_path_str):
                _out_root, _parts_dir, drws_dir, prev_dir, base_name, prev_suffix = _resolve_output_subdirs(
                    job_cfg, spec, preview_tag=preview_tag
                )
                drws_dir.mkdir(parents=True, exist_ok=True)
                prev_dir.mkdir(parents=True, exist_ok=True)
                out_drw = str(drws_dir / f"{base_name}.SLDDRW") if job_cfg.export_slddrw else ""
                out_pdf = str(drws_dir / f"{base_name}.pdf") if job_cfg.export_pdf else ""
                out_dwg = str(drws_dir / f"{base_name}.dwg") if job_cfg.export_dwg else ""
                need_drw = bool(job_cfg.export_slddrw or job_cfg.export_pdf or job_cfg.export_dwg)
                prev_drw = str(prev_dir / f"{base_name}{prev_suffix}_drw.png") if need_drw else ""
                _guarded_log(f"正在仅重出 2D 工程图: {Path(part_path_str).name}")
                out = _call_engine_reannotate(
                    engine,
                    part_path_str,
                    spec,
                    out_drw,
                    out_pdf,
                    out_dwg,
                    prev_drw,
                    _guarded_log,
                )
            else:
                out = _call_engine_build(
                    engine,
                    spec,
                    custom_script=custom_script,
                    source_dxf_path=dxf_path_str,
                    log_cb=_guarded_log,
                    output_subdir="",
                    preview_tag=preview_tag,
                )

            if cancel_event.is_set():
                raise RuntimeError("建模任务已被用户取消。")

            artifacts: Dict[str, Tuple[str, Path]] = {}
            role_paths = {
                "part": out.part_path,
                "step": out.step_path,
                "drawing": out.drawing_path,
                "pdf": out.pdf_path,
                "dwg": out.dwg_path,
                "stl_preview": getattr(out, "stl_preview_path", ""),
                "preview_3d": out.preview_3d_path,
                "preview_3d_back": out.preview_3d_back_path,
                "preview_drw": out.preview_drw_path,
            }
            for role in ARTIFACT_ROLES:
                raw_p = str(role_paths.get(role) or "").strip()
                if not raw_p:
                    continue
                fp = Path(raw_p)
                if fp.is_file():
                    safe_name = sanitize_filename(fp.name)
                    artifacts[role] = (validate_safe_basename(safe_name), fp)

            result_meta: Dict[str, Any] = {
                "calculated_mass_kg": float(out.calculated_mass_kg or 0.0),
                "features": list(out.features or []),
                "log_lines": list(out.log_lines or []),
                "failed_boss_count": int(getattr(out, "failed_boss_count", 0) or 0),
                "failed_cut_count": int(out.failed_cut_count or 0),
                "failed_feature_details": list(getattr(out, "failed_feature_details", None) or []),
                "unconsumed_sketch_count": int(out.unconsumed_sketch_count or 0),
                "drawing_only": bool(out.drawing_only),
            }
            return result_meta, _pack_artifacts_zip(artifacts)

        return engine_runner(job_cfg, _run_with_engine)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _execute_local_build(
    payload: Dict[str, Any],
    *,
    headless: bool,
    log_cb: Callable[[str], None],
    cancel_event: threading.Event,
) -> Tuple[Dict[str, Any], bytes]:
    def _runner(
        job_cfg: AppConfig,
        fn: Callable[[Any], Tuple[Dict[str, Any], bytes]],
    ) -> Tuple[Dict[str, Any], bytes]:
        try:
            import pythoncom as _pythoncom
        except ImportError:
            _pythoncom = None

        com_init = False
        engine: Any = None
        try:
            if _pythoncom is not None:
                _pythoncom.CoInitialize()
                com_init = True
            from bp2sw.sw_engine import SolidWorksEngine

            engine = SolidWorksEngine(job_cfg, manage_com=False)
            return fn(engine)
        finally:
            try:
                _safe_shutdown_engine(engine)
            finally:
                if com_init and _pythoncom is not None:
                    try:
                        _pythoncom.CoUninitialize()
                    except Exception:
                        pass

    return execute_build_with_engine(
        payload,
        base_cfg=AppConfig.load(),
        headless=headless,
        engine_runner=_runner,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )


def _execute_local_ingest_dwg(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], None]:
    raw_filename = payload.get("filename")
    raw_b64 = payload.get("content_b64")
    if not isinstance(raw_filename, str) or not isinstance(raw_b64, str):
        raise ValueError("必须提供字符串字段 filename 和 content_b64")
    safe_name = validate_safe_basename(raw_filename)
    if not safe_name.lower().endswith(".dwg"):
        raise ValueError("仅支持 .dwg 文件转码")
    dwg_bytes = _decode_strict_b64(raw_b64, "content_b64")

    from bp2sw import cad_ingest

    if cad_ingest.find_accoreconsole() is None:
        raise RuntimeError("当前远程节点未检测到 AutoCAD (accoreconsole.exe)，无法转码二进制 .dwg。")

    temp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_relay_dwg_"))
    try:
        dwg_path = temp_dir / safe_name
        _atomic_write_bytes(dwg_path, dwg_bytes)
        result = cad_ingest.ingest_source_file(str(dwg_path), str(temp_dir))

        dxf_name = ""
        dxf_b64 = ""
        raw_dxf_path = str(getattr(result, "dxf_path", "") or "").strip()
        if raw_dxf_path:
            dxf_fp = Path(raw_dxf_path)
            if dxf_fp.is_file():
                dxf_name = validate_safe_basename(sanitize_filename(dxf_fp.name))
                if not dxf_name.lower().endswith(".dxf"):
                    raise ValueError(f"DWG 转码输出文件名必须为 .dxf: {dxf_name!r}")
                dxf_b64 = base64.b64encode(dxf_fp.read_bytes()).decode("ascii")

        render_png_b64 = ""
        raw_png_path = str(getattr(result, "render_png_path", "") or "").strip()
        if raw_png_path:
            png_fp = Path(raw_png_path)
            if png_fp.is_file():
                render_png_b64 = base64.b64encode(png_fp.read_bytes()).decode("ascii")

        raw_attrs = getattr(result, "title_block_attrs", None)
        title_attrs: Dict[str, str] = (
            {str(k): str(v) for k, v in raw_attrs.items()}
            if isinstance(raw_attrs, dict)
            else {}
        )
        return (
            {
                "ok": True,
                "dxf_name": dxf_name,
                "dxf_b64": dxf_b64,
                "render_png_b64": render_png_b64,
                "has_splines": bool(getattr(result, "has_splines", False)),
                "spline_count": int(getattr(result, "spline_count", 0) or 0),
                "vector_summary": str(getattr(result, "vector_summary", "") or ""),
                "title_block_attrs": title_attrs,
            },
            None,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


class OutboundRelayWorker:
    """Outbound worker maintaining heartbeat + long-poll job loop against sw_relay."""

    def __init__(
        self,
        *,
        relay_url: str,
        access_token: str,
        node_id: str,
        display_name: str = "",
        headless: bool = True,
        parallel: int = 1,
        heartbeat_interval_sec: float = 15.0,
        poll_timeout_sec: float = 15.0,
        local_sw_runner: Optional[RunnerFn] = None,
        status_provider: Optional[StatusProviderFn] = None,
    ) -> None:
        self.relay_url = validate_remote_url(relay_url, require_non_empty=True)
        self.node_id = validate_node_id(node_id)
        self.display_name = str(display_name or socket.gethostname() or self.node_id).strip()
        self.headless = bool(headless)
        self.parallel = max(1, int(parallel or 1))
        self.heartbeat_interval_sec = max(0.5, float(heartbeat_interval_sec))
        self.poll_timeout_sec = max(0.5, float(poll_timeout_sec))
        self._local_sw_runner = local_sw_runner
        self._status_provider = status_provider

        self.transport = HttpRelayTransport(
            relay_url=self.relay_url,
            access_token=access_token,
            node_id=self.node_id,
            display_name=self.display_name,
            parallel=self.parallel,
        )

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._connected_event = threading.Event()
        self._running = False
        self._connected = False
        self._last_error = ""
        self._running_jobs = 0
        self._completed_jobs = 0
        self._failed_jobs = 0
        self._poll_thread: Optional[threading.Thread] = None
        self._heartbeat_thread: Optional[threading.Thread] = None

    def _collect_status(self) -> Dict[str, Any]:
        status: Dict[str, Any] = {}
        if self._status_provider is not None:
            try:
                provided = self._status_provider()
                if isinstance(provided, dict):
                    status.update(provided)
            except Exception as exc:
                logger.debug("Relay status_provider error: %s", exc)
        with self._lock:
            status.setdefault("running_jobs", self._running_jobs)
            status.setdefault("queued_jobs", 0)
            status.setdefault("sw_connected", False)
            status.setdefault("sw_message", "云端中继节点在线（按需连接 SolidWorks）")
            status["parallel"] = self.parallel
        return status

    def _set_error(self, message: str, *, connected: Optional[bool] = None) -> None:
        with self._lock:
            self._last_error = str(message)
            if connected is not None:
                self._connected = connected
                if connected:
                    self._connected_event.set()
                else:
                    self._connected_event.clear()

    def _handle_fatal_unauthorized(self, exc: RelayHTTPError) -> None:
        logger.error("Relay worker stopped due to unauthorized response: %s", exc)
        self._set_error(str(exc), connected=False)
        self._stop_event.set()

    def _run_default_runner(
        self,
        kind: str,
        payload: Dict[str, Any],
        log_cb: Callable[[str], None],
        cancel_event: threading.Event,
    ) -> Tuple[Dict[str, Any], Optional[bytes]]:
        if kind == "ingest_dwg":
            return _execute_local_ingest_dwg(payload)
        if kind == "build":
            return _execute_local_build(
                payload,
                headless=self.headless,
                log_cb=log_cb,
                cancel_event=cancel_event,
            )
        raise ValueError(f"Unsupported relay job kind: {kind!r}")

    def _execute_job(self, job: Dict[str, Any]) -> None:
        job_id = str(job.get("job_id") or "").strip()
        kind = str(job.get("kind") or "build").strip()
        payload = job.get("payload")
        if not job_id or not isinstance(payload, dict):
            return

        cancel_event = threading.Event()
        with self._lock:
            self._running_jobs += 1

        def _log_cb(msg: str) -> None:
            line = str(msg)
            try:
                cancel_req = self.transport.send_progress(job_id, [line], status="running")
                if cancel_req:
                    cancel_event.set()
            except RelayHTTPError as exc:
                if exc.status_code == 401:
                    self._handle_fatal_unauthorized(exc)
                    cancel_event.set()
                elif exc.status_code in (404, 410):
                    # Job was cancelled and cleaned up by the client; abort local work promptly.
                    cancel_event.set()
            except Exception as exc:
                logger.debug("Relay progress update failed for %s: %s", job_id, exc)

        runner = self._local_sw_runner if self._local_sw_runner is not None else self._run_default_runner
        try:
            result, artifacts_zip = runner(kind, payload, _log_cb, cancel_event)
            if cancel_event.is_set():
                try:
                    self.transport.report_failure(job_id, "建模任务已被用户取消。", error_type="Cancelled")
                except Exception:
                    pass
                return
            self.transport.upload_result(
                job_id,
                result if isinstance(result, dict) else {},
                artifacts_zip=artifacts_zip,
            )
            with self._lock:
                self._completed_jobs += 1
        except RelayHTTPError as exc:
            if exc.status_code == 401:
                self._handle_fatal_unauthorized(exc)
                return
            with self._lock:
                self._failed_jobs += 1
            try:
                self.transport.report_failure(job_id, str(exc), error_type="RelayHTTPError")
            except Exception:
                pass
        except Exception as exc:
            cancelled = cancel_event.is_set()
            if not cancelled:
                with self._lock:
                    self._failed_jobs += 1
            err_type = (
                "Cancelled"
                if cancelled
                else ("CustomScriptExecutionError" if isinstance(exc, CustomScriptExecutionError) else type(exc).__name__)
            )
            try:
                self.transport.report_failure(job_id, str(exc), error_type=err_type)
            except RelayHTTPError as r_exc:
                if r_exc.status_code == 401:
                    self._handle_fatal_unauthorized(r_exc)
            except Exception:
                pass
        finally:
            with self._lock:
                self._running_jobs = max(0, self._running_jobs - 1)

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self.heartbeat_interval_sec):
            if not self._connected_event.is_set():
                continue
            try:
                self.transport.heartbeat(self._collect_status())
            except RelayHTTPError as exc:
                if exc.status_code == 401:
                    self._handle_fatal_unauthorized(exc)
                    return
                self._set_error(str(exc), connected=False)
            except Exception as exc:
                self._set_error(str(exc), connected=False)

    def _poll_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            if not self._connected_event.is_set():
                try:
                    self.transport.connect()
                    self.transport.heartbeat(self._collect_status())
                    self._set_error("", connected=True)
                    backoff = 1.0
                except RelayHTTPError as exc:
                    if exc.status_code == 401:
                        self._handle_fatal_unauthorized(exc)
                        return
                    self._set_error(str(exc), connected=False)
                    self._stop_event.wait(backoff)
                    backoff = min(15.0, backoff * 2.0)
                    continue
                except Exception as exc:
                    self._set_error(str(exc), connected=False)
                    self._stop_event.wait(backoff)
                    backoff = min(15.0, backoff * 2.0)
                    continue

            try:
                job = self.transport.poll_next_job(timeout_sec=self.poll_timeout_sec)
                backoff = 1.0
                if job is None:
                    continue
                self._execute_job(job)
            except RelayHTTPError as exc:
                if exc.status_code == 401:
                    self._handle_fatal_unauthorized(exc)
                    return
                self._set_error(str(exc), connected=False)
                self._stop_event.wait(backoff)
                backoff = min(15.0, backoff * 2.0)
            except Exception as exc:
                self._set_error(str(exc), connected=False)
                self._stop_event.wait(backoff)
                backoff = min(15.0, backoff * 2.0)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._connected_event.clear()
            self._running = True
            self._connected = False
            self._last_error = ""
            poll_th = threading.Thread(
                target=self._poll_loop,
                name=f"SWRelayWorker-Poll-{self.node_id[:16]}",
                daemon=True,
            )
            hb_th = threading.Thread(
                target=self._heartbeat_loop,
                name=f"SWRelayWorker-HB-{self.node_id[:16]}",
                daemon=True,
            )
            self._poll_thread = poll_th
            self._heartbeat_thread = hb_th
        poll_th.start()
        hb_th.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        with self._lock:
            was_running = self._running
            self._running = False
            poll_th = self._poll_thread
            hb_th = self._heartbeat_thread
            self._poll_thread = None
            self._heartbeat_thread = None
            self._connected = False
            self._connected_event.clear()
        if was_running:
            self.transport.close()
        deadline = time.monotonic() + max(0.5, float(timeout))
        if poll_th is not None and poll_th.is_alive():
            poll_th.join(timeout=max(0.1, deadline - time.monotonic()))
        if hb_th is not None and hb_th.is_alive():
            hb_th.join(timeout=max(0.1, deadline - time.monotonic()))

    def status_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "connected": self._connected,
                "node_id": self.node_id,
                "display_name": self.display_name,
                "last_error": self._last_error,
                "running_jobs": self._running_jobs,
                "completed_jobs": self._completed_jobs,
                "failed_jobs": self._failed_jobs,
            }
