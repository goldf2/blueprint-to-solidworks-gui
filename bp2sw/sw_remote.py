"""Remote SolidWorks modeling machine HTTP server, client, and CLI (100% stdlib)."""

from __future__ import annotations

import argparse
import base64
import binascii
import dataclasses
import hmac
import inspect
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from .config import AppConfig
from .schemas import BlueprintSpec
from .sw_engine import BuildOutput, CustomScriptExecutionError, sanitize_filename
from .version import APP_VERSION

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES: int = 100 * 1024 * 1024  # 100 MB
MAX_ZIP_EXTRACT_BYTES: int = 250 * 1024 * 1024  # 250 MB
MAX_ZIP_RESPONSE_BYTES: int = MAX_ZIP_EXTRACT_BYTES + 2 * 1024 * 1024
DEFAULT_JOB_TTL_SEC: float = 1800.0
DEFAULT_SERVER_PORT: int = 8765
SERVER_PROTOCOL_VERSION: str = "1.1"
PARALLEL_MAX: int = 4

JOB_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
ARTIFACT_ROLES: Tuple[str, ...] = (
    "part",
    "step",
    "drawing",
    "pdf",
    "dwg",
    "stl_preview",
    "preview_3d",
    "preview_3d_back",
    "preview_drw",
)
_BOOL_EXPORT_OPTIONS: Tuple[str, ...] = (
    "export_sldprt",
    "export_step",
    "export_slddrw",
    "export_pdf",
    "export_dwg",
    "export_stl_preview",
    "sw_headless_mode",
    "sw_hide_documents",
    "sw_export_previews_in_headless",
    "use_type_subfolders",
)
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


def get_local_lan_ip() -> str:
    """Best-effort detection of the local LAN IPv4 address without sending network traffic."""
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return "127.0.0.1"


def validate_remote_url(raw_url: str, *, require_non_empty: bool = True) -> str:
    """Validate and normalize an http/https remote SW modeling machine URL."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        if require_non_empty:
            raise ValueError("远程 SW 建模机地址不能为空，请填写 http://<IP>:8765")
        return ""
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError(f"远程 SW 建模机地址包含非法空白或控制字符：{cleaned}")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"无效的远程 SW 建模机地址（仅支持 http:// 或 https:// 且须包含主机名）：{cleaned}"
        )
    # Trigger ValueError on malformed/out-of-range ports.
    _ = parsed.port
    return cleaned


def _validate_no_control_chars(value: str, field_name: str) -> str:
    """Reject ASCII control characters (0x00-0x1F, 0x7F) including CR/LF/NUL."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field_name} 包含非法控制字符或换行符")
    return value


def encode_pairing_payload(url: str, token: str) -> str:
    """Encode a validated remote SW server URL and Bearer token as compact JSON."""
    if not isinstance(url, str):
        raise ValueError("远程 SW 建模机地址必须是字符串")
    if not isinstance(token, str):
        raise ValueError("访问密钥 (Token) 必须是字符串")
    _validate_no_control_chars(url, "远程 SW 建模机地址")
    _validate_no_control_chars(token, "访问密钥 (Token)")
    clean_url = validate_remote_url(url, require_non_empty=True)
    clean_token = token.strip()
    return json.dumps({"url": clean_url, "token": clean_token}, ensure_ascii=False)


def parse_pairing_payload(raw_text: str) -> Tuple[str, str]:
    """Parse a JSON object or bp2sw://remote?url=...&token=... pairing payload."""
    if not isinstance(raw_text, str):
        raise ValueError("配对配置必须是字符串")
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("配对配置不能为空")

    raw_url: str
    raw_token: str
    if stripped.lower().startswith("bp2sw://"):
        _validate_no_control_chars(stripped, "配对链接")
        parsed = urllib.parse.urlparse(stripped)
        if parsed.scheme.lower() != "bp2sw" or parsed.netloc.lower() != "remote" or parsed.path not in ("", "/"):
            raise ValueError("无效的配对链接协议，期望 bp2sw://remote?url=...&token=...")
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        url_vals = qs.get("url")
        if not url_vals or len(url_vals) != 1:
            raise ValueError("配对链接必须包含且仅包含一个 url 参数")
        tok_vals = qs.get("token")
        if tok_vals is not None and len(tok_vals) != 1:
            raise ValueError("配对链接包含重复的 token 参数")
        raw_url = url_vals[0]
        raw_token = tok_vals[0] if tok_vals is not None else ""
    elif stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError as exc:
            raise ValueError("配对配置不是有效的 JSON 对象") from exc
        if not isinstance(data, dict):
            raise ValueError("配对配置必须是 JSON 对象")
        if "url" not in data or not isinstance(data["url"], str):
            raise ValueError("配对配置缺少有效的字符串字段 url")
        if "token" in data and not isinstance(data["token"], str):
            raise ValueError("配对配置字段 token 必须是字符串")
        raw_url = data["url"]
        raw_token = data.get("token", "")
    else:
        raise ValueError("无法识别的配对配置格式，请提供 JSON 对象或 bp2sw://remote?... 链接")

    _validate_no_control_chars(raw_url, "远程 SW 建模机地址")
    _validate_no_control_chars(raw_token, "访问密钥 (Token)")
    clean_url = validate_remote_url(raw_url, require_non_empty=True)
    return clean_url, raw_token.strip()


def validate_safe_basename(name: str) -> str:
    """Strictly validate a single filename component (no separators, traversal, drive, or NUL)."""
    raw = str(name or "")
    if not raw or raw in (".", ".."):
        raise ValueError(f"非法文件名：{raw!r}")
    if any(ch in raw for ch in ("/", "\\", ":", "\x00", "\r", "\n")):
        raise ValueError(f"文件名包含非法路径字符：{raw!r}")
    if any(ord(ch) < 32 for ch in raw):
        raise ValueError(f"文件名包含控制字符：{raw!r}")
    if ".." in raw.split("/"):
        raise ValueError(f"文件名包含路径穿越段：{raw!r}")
    if Path(raw).name != raw:
        raise ValueError(f"文件名必须是纯文件名：{raw!r}")
    return raw


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _decode_strict_b64(b64_text: str, field_name: str) -> bytes:
    if not isinstance(b64_text, str):
        raise ValueError(f"{field_name} 必须是 base64 字符串")
    try:
        return base64.b64decode(b64_text.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"{field_name} base64 解码失败") from exc


def _resolve_output_subdirs(
    cfg: AppConfig,
    spec: BlueprintSpec,
    *,
    output_subdir: str = "",
    preview_tag: str = "",
    source_path: str = "",
) -> Tuple[Path, Path, Path, Path, str, str]:
    if (
        getattr(cfg, "output_layout_mode", "centralized") == "sidecar"
        and source_path
        and os.path.isfile(source_path)
    ):
        from .sidecar_store import ensure_companion_dirs, resolve_companion_layout

        layout = resolve_companion_layout(source_path)
        sc_ok, sc_err = ensure_companion_dirs(layout)
        if sc_ok:
            return (
                layout.companion_dir,
                layout.companion_dir,
                layout.companion_dir,
                layout.preview_dir,
                layout.sldprt_path.stem,
                "",
            )
        logger.warning("无法在原图目录创建伴生输出文件夹，已回退到集中输出目录: %s", sc_err)

    out_root = Path(cfg.output_dir)
    parts_dir = cfg.resolve_parts_dir()
    drws_dir = cfg.resolve_drawings_dir()
    if output_subdir and output_subdir.strip():
        subdir_clean = sanitize_filename(
            output_subdir.replace("/", "_").replace("\\", "_")
        ).strip(". ")[:48]
        if subdir_clean and subdir_clean not in (".", ".."):
            cand_parts = (parts_dir / subdir_clean).resolve()
            cand_drws = (drws_dir / subdir_clean).resolve()
            if cand_parts.is_relative_to(parts_dir.resolve()) and cand_drws.is_relative_to(
                drws_dir.resolve()
            ):
                parts_dir = parts_dir / subdir_clean
                drws_dir = drws_dir / subdir_clean
    prev_dir = out_root / "_previews"
    dn = (spec.drawing_number or "").strip()
    pn = (spec.part_name or "").strip()
    base_name = sanitize_filename("_".join(p for p in (dn, pn) if p) or "Part")
    prev_suffix = (
        f"_{sanitize_filename(preview_tag)[:16]}"
        if (preview_tag and preview_tag.strip())
        else ""
    )
    return out_root, parts_dir, drws_dir, prev_dir, base_name, prev_suffix


def _sanitize_export_options(raw_opts: Any) -> Dict[str, Any]:
    if raw_opts is None:
        return {}
    if not isinstance(raw_opts, dict):
        raise ValueError("export_options 必须是 JSON 对象")
    sanitized: Dict[str, Any] = {}
    for key in _BOOL_EXPORT_OPTIONS:
        if key in raw_opts:
            if not isinstance(raw_opts[key], bool):
                raise ValueError(f"export_options.{key} 必须是布尔值")
            sanitized[key] = raw_opts[key]
    if "machine_model_default" in raw_opts:
        val = raw_opts["machine_model_default"]
        if not isinstance(val, str):
            raise ValueError("export_options.machine_model_default 必须是字符串")
        sanitized["machine_model_default"] = val.strip()[:128]
    return sanitized


def _call_engine_build(
    engine: Any,
    spec: BlueprintSpec,
    *,
    custom_script: str,
    source_dxf_path: str,
    log_cb: Callable[[str], None],
    output_subdir: str,
    preview_tag: str,
) -> BuildOutput:
    params = inspect.signature(engine.build_part_and_drawing).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, Any] = {
        "custom_script": custom_script,
        "source_dxf_path": source_dxf_path,
        "log_cb": log_cb,
    }
    if has_var_kw or "output_subdir" in params:
        kwargs["output_subdir"] = output_subdir
    if has_var_kw or "preview_tag" in params:
        kwargs["preview_tag"] = preview_tag
    return engine.build_part_and_drawing(spec, **kwargs)


def _call_engine_reannotate(
    engine: Any,
    part_path: str,
    spec: BlueprintSpec,
    out_drw: str,
    out_pdf: str,
    out_dwg: str,
    prev_drw: str,
    log_cb: Callable[[str], None],
) -> BuildOutput:
    params = inspect.signature(engine.rebuild_drawing_only).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw or "progress_cb" in params:
        return engine.rebuild_drawing_only(
            part_path, spec, out_drw, out_pdf, out_dwg, prev_drw, progress_cb=log_cb
        )
    return engine.rebuild_drawing_only(part_path, spec, out_drw, out_pdf, out_dwg, prev_drw)


def _valid_pid(val: object) -> Optional[int]:
    return val if (isinstance(val, int) and not isinstance(val, bool) and val > 0) else None


def _call_engine_connect(
    engine: Any,
    *,
    avoid_pids: Optional[Set[int]] = None,
) -> Tuple[bool, str]:
    """Call engine.connect passing avoid_pids only when accepted by signature."""
    params = inspect.signature(engine.connect).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, Any] = {}
    if (has_var_kw or "avoid_pids" in params) and avoid_pids is not None:
        kwargs["avoid_pids"] = avoid_pids
    return engine.connect(**kwargs)


def _safe_shutdown_engine(engine: Any, *, close_owned_sw: Optional[bool] = None) -> None:
    if engine is None:
        return
    fn = getattr(engine, "shutdown", None)
    if callable(fn):
        try:
            if close_owned_sw is not None:
                params = inspect.signature(fn).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if has_var_kw or "close_owned_sw" in params:
                    fn(close_owned_sw=close_owned_sw)
                    return
            fn()
        except Exception as exc:
            logger.debug("Remote SW engine shutdown error: %s", exc)


@dataclass
class _RemoteJob:
    job_id: str
    spec: BlueprintSpec
    custom_script: str
    source_dxf_path: str
    repair_mode: str
    existing_part_path: str
    export_options: Dict[str, Any]
    preview_tag: str
    temp_dir: Path
    status: str = "queued"
    created_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    logs: List[str] = field(default_factory=list)
    error: str = ""
    error_type: str = ""
    result: Optional[Dict[str, Any]] = None
    artifacts: Dict[str, Tuple[str, Path]] = field(default_factory=dict)  # role -> (safe_name, path)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    delete_on_finish: bool = False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent Bearer token leakage and SSRF via HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"远程建模机返回未授权的重定向响应 (HTTP {code})",
            headers,
            fp,
        )


class _RemoteHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], handler_cls, owner: "RemoteSWModelingServer"):
        self.owner = owner
        super().__init__(server_address, handler_cls)


def _make_handler_class() -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress raw request logging so credentials/query strings never hit stderr.
            return

        @property
        def _owner(self) -> "RemoteSWModelingServer":
            return self.server.owner  # type: ignore[attr-defined]

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_json(self, code: int, message: str) -> None:
            self._send_json(code, {"error": message})

        def _check_auth(self) -> bool:
            expected = self._owner._token
            if not expected:
                return True
            auth_hdr = str(self.headers.get("Authorization") or "")
            parts = auth_hdr.split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                self._send_error_json(401, "未授权：缺少有效的 Bearer Token")
                return False
            provided = parts[1].strip()
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                expected.encode("utf-8"),
            ):
                self._send_error_json(401, "未授权：Bearer Token 不正确")
                return False
            return True

        def _read_json_body(self) -> Optional[Dict[str, Any]]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_error_json(400, "缺少 Content-Length 请求头")
                return None
            try:
                content_len = int(raw_len.strip())
            except ValueError:
                self._send_error_json(400, "无效的 Content-Length 请求头")
                return None
            if content_len < 0:
                self._send_error_json(400, "Content-Length 不能为负数")
                return None
            if content_len > MAX_REQUEST_BYTES:
                self._send_error_json(413, f"请求体超过上限 ({MAX_REQUEST_BYTES // (1024 * 1024)} MB)")
                return None

            chunks: List[bytes] = []
            remaining = content_len
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    self._send_error_json(400, "请求体读取不完整")
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_error_json(400, "请求体不是有效的 UTF-8 JSON")
                return None
            if not isinstance(data, dict):
                self._send_error_json(400, "请求体必须是 JSON 对象")
                return None
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if not self._check_auth():
                return
            self._owner._cleanup_expired_jobs()

            if path == "/api/v1/health":
                self._send_json(200, self._owner.health_payload())
                return

            if path == "/api/v1/jobs":
                self._send_json(200, {"jobs": self._owner.list_jobs()})
                return

            m_zip = re.fullmatch(r"/api/v1/jobs/([^/]+)/artifacts\.zip", path)
            if m_zip:
                job_id = m_zip.group(1)
                if not JOB_ID_RE.match(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                code, zip_bytes, err_msg = self._owner.build_artifacts_zip(job_id)
                if code != 200 or zip_bytes is None:
                    self._send_error_json(code, err_msg)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(zip_bytes)
                return

            m_job = re.fullmatch(r"/api/v1/jobs/([^/]+)", path)
            if m_job:
                job_id = m_job.group(1)
                if not JOB_ID_RE.match(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                raw_off = qs.get("log_offset", ["0"])[0]
                try:
                    log_offset = max(0, int(raw_off))
                except ValueError:
                    self._send_error_json(400, "log_offset 必须是非负整数")
                    return
                snap = self._owner.get_job_snapshot(job_id, log_offset=log_offset)
                if snap is None:
                    self._send_error_json(404, "未找到指定建模任务")
                    return
                self._send_json(200, snap)
                return

            self._send_error_json(404, "接口不存在")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if not self._check_auth():
                return
            self._owner._cleanup_expired_jobs()

            if path == "/api/v1/ingest/dwg":
                body = self._read_json_body()
                if body is None:
                    return
                code, resp_payload = self._owner.ingest_dwg(body)
                self._send_json(code, resp_payload)
                return

            if path == "/api/v1/jobs":
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    job_id = self._owner.submit_job(body)
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except RuntimeError as exc:
                    self._send_error_json(503, str(exc))
                    return
                self._send_json(202, {"job_id": job_id})
                return

            m_cancel = re.fullmatch(r"/api/v1/jobs/([^/]+)/cancel", path)
            if m_cancel:
                job_id = m_cancel.group(1)
                if not JOB_ID_RE.match(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                res = self._owner.cancel_job(job_id)
                if res is None:
                    self._send_error_json(404, "未找到指定建模任务")
                    return
                self._send_json(200, res)
                return

            self._send_error_json(404, "接口不存在")

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if not self._check_auth():
                return
            m_del = re.fullmatch(r"/api/v1/jobs/([^/]+)", path)
            if m_del:
                job_id = m_del.group(1)
                if not JOB_ID_RE.match(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                code, payload = self._owner.delete_job(job_id)
                self._send_json(code, payload)
                return
            self._send_error_json(404, "接口不存在")

    return _Handler


class RemoteSWModelingServer:
    """In-process LAN HTTP server dispatching jobs onto a pool of STA SolidWorks worker threads."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_SERVER_PORT,
        token: str = "",
        headless: bool = True,
        parallel: int = 1,
        allow_unauthenticated: bool = False,
        job_ttl_sec: float = DEFAULT_JOB_TTL_SEC,
        engine_factory: Optional[Callable[[AppConfig], Any]] = None,
        dwg_ingester: Optional[Callable[[Path, Path], Any]] = None,
    ) -> None:
        self.host = (host or "127.0.0.1").strip()
        self.requested_port = int(port)
        self.bound_port: int = 0
        self.headless = bool(headless)
        requested_parallel = max(1, min(PARALLEL_MAX, int(parallel)))
        self._engine_factory = engine_factory
        self._dwg_ingester = dwg_ingester
        if requested_parallel > 1 and not self.headless and engine_factory is None:
            logger.warning(
                "RemoteSWModelingServer: parallel=%d requires headless=True for isolated real "
                "SolidWorks instances; clamping parallel to 1.",
                requested_parallel,
            )
            self.parallel = 1
        else:
            self.parallel = requested_parallel
        self.allow_unauthenticated = bool(allow_unauthenticated)
        self.job_ttl_sec = max(1.0, float(job_ttl_sec))

        cleaned_token = str(token or "").strip()
        if not cleaned_token and not is_loopback_host(self.host) and not self.allow_unauthenticated:
            cleaned_token = secrets.token_urlsafe(18)
        self._token: str = cleaned_token

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: Dict[str, _RemoteJob] = {}
        self._queue: Deque[str] = deque()
        self._running_job_ids: Set[str] = set()
        self._stop_flag: bool = False
        self._running: bool = False
        self._worker_sw_connected: Dict[int, bool] = {}
        self._worker_sw_messages: Dict[int, str] = {}
        self._worker_sw_pids: Dict[int, int] = {}
        self._sw_connected: bool = False
        self._sw_message: str = "远程建模机已就绪（按需连接 SolidWorks）"
        self._completed_count: int = 0
        self._failed_count: int = 0
        self._httpd: Optional[_RemoteHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._worker_threads: List[threading.Thread] = []
        self._hostname: str = socket.gethostname()

    @property
    def token(self) -> str:
        """Configured or auto-generated Bearer token (never included in status_snapshot/logs)."""
        return self._token

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start_in_background(self) -> Tuple[str, int, str]:
        """Start the HTTP listener and STA worker thread; returns (host, bound_port, token)."""
        with self._lock:
            if self._running:
                return self.host, self.bound_port, self._token
            self._stop_flag = False

        handler_cls = _make_handler_class()
        httpd = _RemoteHTTPServer((self.host, self.requested_port), handler_cls, self)
        bound_port = int(httpd.server_address[1])

        http_th = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="RemoteSW-HTTP",
            daemon=True,
        )
        worker_threads = [
            threading.Thread(
                target=self._run_sta_worker,
                args=(idx,),
                name=f"RemoteSW-STA-{idx}",
                daemon=True,
            )
            for idx in range(1, self.parallel + 1)
        ]
        with self._lock:
            self._httpd = httpd
            self.bound_port = bound_port
            self._http_thread = http_th
            self._worker_threads = list(worker_threads)
            self._running = True

        for worker_th in worker_threads:
            worker_th.start()
        http_th.start()
        return self.host, self.bound_port, self._token

    def stop(self, timeout: float = 5.0) -> None:
        """Gracefully stop HTTP serving, cancel active jobs, shut down SW engines, and remove temp dirs."""
        with self._cond:
            self._stop_flag = True
            self._running = False
            for job in self._jobs.values():
                job.cancel_event.set()
                if job.status == "queued":
                    job.status = "cancelled"
                    job.finished_at = time.monotonic()
            self._queue.clear()
            httpd = self._httpd
            http_th = self._http_thread
            worker_threads = list(self._worker_threads)
            self._httpd = None
            self._http_thread = None
            self._worker_threads.clear()
            self._cond.notify_all()

        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception as exc:
                logger.debug("RemoteSW httpd shutdown warning: %s", exc)
            try:
                httpd.server_close()
            except Exception as exc:
                logger.debug("RemoteSW httpd close warning: %s", exc)

        deadline = time.monotonic() + max(0.5, float(timeout))
        if http_th is not None and http_th.is_alive():
            http_th.join(timeout=max(0.1, deadline - time.monotonic()))
        for worker_th in worker_threads:
            if worker_th.is_alive():
                worker_th.join(timeout=max(0.1, deadline - time.monotonic()))

        with self._lock:
            temp_dirs = [job.temp_dir for job in self._jobs.values()]
            self._jobs.clear()
            self._running_job_ids.clear()
            self._worker_sw_connected.clear()
            self._worker_sw_messages.clear()
            self._worker_sw_pids.clear()
            self._sw_connected = False
        for tdir in temp_dirs:
            shutil.rmtree(tdir, ignore_errors=True)

    def _has_dwg_converter(self) -> bool:
        if self._dwg_ingester is not None:
            return True
        from . import cad_ingest

        return cad_ingest.find_accoreconsole() is not None

    def health_payload(self) -> Dict[str, Any]:
        dwg_ingest_ok = self._has_dwg_converter()
        with self._lock:
            queued = sum(1 for j in self._jobs.values() if j.status == "queued")
            running_cnt = len(self._running_job_ids)
            return {
                "ok": True,
                "app_version": APP_VERSION,
                "protocol_version": SERVER_PROTOCOL_VERSION,
                "server_mode": "standalone",
                "capabilities": {
                    "stl_preview": True,
                    "dwg_ingest": dwg_ingest_ok,
                    "parallel_max": PARALLEL_MAX,
                    "relay_ready": True,
                },
                "sw_connected": self._sw_connected,
                "sw_message": self._sw_message,
                "busy": running_cnt > 0,
                "parallel": self.parallel,
                "running_job_id": next(iter(self._running_job_ids), None),
                "queued_jobs": queued,
                "queued_count": queued,
                "running_jobs": running_cnt,
                "running_count": running_cnt,
                "completed_jobs": self._completed_count,
                "completed_count": self._completed_count,
                "failed_jobs": self._failed_count,
                "failed_count": self._failed_count,
                "hostname": self._hostname,
            }

    def list_jobs(self) -> List[Dict[str, Any]]:
        """Return safe job summaries without raw tokens or server filesystem paths."""
        with self._lock:
            items: List[Dict[str, Any]] = []
            for job in self._jobs.values():
                items.append(
                    {
                        "job_id": job.job_id,
                        "status": job.status,
                        "drawing_number": str(job.spec.drawing_number or ""),
                        "part_name": str(job.spec.part_name or ""),
                        "error": job.error,
                        "error_type": job.error_type,
                        "log_count": len(job.logs),
                    }
                )
            return items

    def ingest_dwg(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """Validate and transcode a base64-encoded .dwg file via AutoCAD accoreconsole or injected ingester."""
        raw_filename = body.get("filename")
        raw_b64 = body.get("content_b64")
        if not isinstance(raw_filename, str) or not isinstance(raw_b64, str):
            return 400, {"error": "必须提供字符串字段 filename 和 content_b64"}
        try:
            safe_name = validate_safe_basename(raw_filename)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not safe_name.lower().endswith(".dwg"):
            return 400, {"error": "仅支持 .dwg 文件转码"}
        try:
            dwg_bytes = _decode_strict_b64(raw_b64, "content_b64")
        except ValueError as exc:
            return 400, {"error": str(exc)}

        if self._dwg_ingester is None:
            from . import cad_ingest

            if cad_ingest.find_accoreconsole() is None:
                return 501, {
                    "error": "当前远程节点未检测到 AutoCAD (accoreconsole.exe)，无法转码二进制 .dwg。",
                    "code": "DWG_CONVERTER_UNAVAILABLE",
                }
            ingester: Callable[[Path, Path], Any] = lambda src, out_dir: cad_ingest.ingest_source_file(
                str(src), str(out_dir)
            )
        else:
            ingester = self._dwg_ingester

        temp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_dwg_"))
        try:
            dwg_path = temp_dir / safe_name
            _atomic_write_bytes(dwg_path, dwg_bytes)
            result = ingester(dwg_path, temp_dir)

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
            return 200, {
                "ok": True,
                "dxf_name": dxf_name,
                "dxf_b64": dxf_b64,
                "render_png_b64": render_png_b64,
                "has_splines": bool(getattr(result, "has_splines", False)),
                "spline_count": int(getattr(result, "spline_count", 0) or 0),
                "vector_summary": str(getattr(result, "vector_summary", "") or ""),
                "title_block_attrs": title_attrs,
            }
        except ValueError as exc:
            return 400, {"error": f"DWG 转码输出校验失败: {exc}"}
        except Exception as exc:
            return 500, {"error": f"DWG 转码失败: {exc}"}
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def status_snapshot(self) -> Dict[str, Any]:
        """Return safe UI/monitoring snapshot WITHOUT exposing any raw token value."""
        with self._lock:
            queued = sum(1 for j in self._jobs.values() if j.status == "queued")
            running_cnt = len(self._running_job_ids)
            return {
                "running": self._running,
                "host": self.host,
                "port": self.bound_port or self.requested_port,
                "token_required": bool(self._token),
                "sw_connected": self._sw_connected,
                "sw_message": self._sw_message,
                "busy": running_cnt > 0,
                "parallel": self.parallel,
                "running_job_id": next(iter(self._running_job_ids), None),
                "queued_jobs": queued,
                "queued_count": queued,
                "running_jobs": running_cnt,
                "running_count": running_cnt,
                "completed_jobs": self._completed_count,
                "completed_count": self._completed_count,
                "failed_jobs": self._failed_count,
                "failed_count": self._failed_count,
                "hostname": self._hostname,
            }

    def submit_job(self, body: Dict[str, Any]) -> str:
        raw_spec = body.get("spec")
        if not isinstance(raw_spec, dict):
            raise ValueError("缺少有效的 spec 对象")
        try:
            spec = BlueprintSpec.model_validate(raw_spec)
        except Exception as exc:
            raise ValueError(f"spec 参数校验失败: {exc}") from exc

        custom_script = body.get("custom_script") or ""
        if not isinstance(custom_script, str):
            raise ValueError("custom_script 必须是字符串")

        repair_mode = str(body.get("repair_mode") or "rebuild_3d").strip()
        if repair_mode not in ("rebuild_3d", "reannotate_2d"):
            raise ValueError(f"不支持的 repair_mode: {repair_mode}")

        preview_tag = str(body.get("preview_tag") or "").strip()
        if preview_tag:
            preview_tag = sanitize_filename(preview_tag)[:16]

        export_options = _sanitize_export_options(body.get("export_options"))

        source_dxf_name = body.get("source_dxf_name") or ""
        source_dxf_b64 = body.get("source_dxf_b64") or ""
        dxf_bytes: Optional[bytes] = None
        if source_dxf_name or source_dxf_b64:
            if not (source_dxf_name and source_dxf_b64):
                raise ValueError("source_dxf_name 与 source_dxf_b64 必须同时提供")
            source_dxf_name = validate_safe_basename(str(source_dxf_name))
            dxf_bytes = _decode_strict_b64(source_dxf_b64, "source_dxf_b64")

        existing_part_name = body.get("existing_part_name") or ""
        existing_part_b64 = body.get("existing_part_b64") or ""
        part_bytes: Optional[bytes] = None
        if existing_part_name or existing_part_b64:
            if not (existing_part_name and existing_part_b64):
                raise ValueError("existing_part_name 与 existing_part_b64 必须同时提供")
            existing_part_name = validate_safe_basename(str(existing_part_name))
            part_bytes = _decode_strict_b64(existing_part_b64, "existing_part_b64")

        job_id = uuid.uuid4().hex
        temp_dir = Path(tempfile.mkdtemp(prefix=f"bp2sw_rjob_{job_id[:8]}_"))
        try:
            inputs_dir = temp_dir / "inputs"
            inputs_dir.mkdir(parents=True, exist_ok=True)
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
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        job = _RemoteJob(
            job_id=job_id,
            spec=spec,
            custom_script=custom_script,
            source_dxf_path=dxf_path_str,
            repair_mode=repair_mode,
            existing_part_path=part_path_str,
            export_options=export_options,
            preview_tag=preview_tag,
            temp_dir=temp_dir,
        )
        with self._cond:
            if self._stop_flag or not self._running:
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise RuntimeError("远程建模机服务正在停止，暂不接收新任务")
            self._jobs[job_id] = job
            self._queue.append(job_id)
            self._cond.notify_all()
        return job_id

    def get_job_snapshot(self, job_id: str, *, log_offset: int = 0) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            total = len(job.logs)
            safe_off = min(max(0, int(log_offset)), total)
            return {
                "job_id": job.job_id,
                "status": job.status,
                "logs": list(job.logs[safe_off:]),
                "next_log_offset": total,
                "error": job.error,
                "error_type": job.error_type,
                "result": dict(job.result) if job.result is not None else None,
            }

    def build_artifacts_zip(self, job_id: str) -> Tuple[int, Optional[bytes], str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return 404, None, "未找到指定建模任务"
            if job.status != "completed":
                return 409, None, f"任务尚未完成 (当前状态: {job.status})"
            artifacts = dict(job.artifacts)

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
        return 200, buf.getvalue(), ""

    def cancel_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.cancel_event.set()
            if job.status == "queued":
                job.status = "cancelled"
                job.finished_at = time.monotonic()
                try:
                    self._queue.remove(job_id)
                except ValueError:
                    pass
                job.logs.append("任务已在排队阶段取消")
            return {"job_id": job.job_id, "status": job.status}

    def delete_job(self, job_id: str) -> Tuple[int, Dict[str, Any]]:
        temp_to_delete: Optional[Path] = None
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return 404, {"error": "未找到指定建模任务"}
            if job.status in _TERMINAL_STATUSES:
                self._jobs.pop(job_id, None)
                temp_to_delete = job.temp_dir
                code = 200
                payload: Dict[str, Any] = {"deleted": True}
            else:
                job.cancel_event.set()
                job.delete_on_finish = True
                if job.status == "queued":
                    job.status = "cancelled"
                    job.finished_at = time.monotonic()
                    try:
                        self._queue.remove(job_id)
                    except ValueError:
                        pass
                    self._jobs.pop(job_id, None)
                    temp_to_delete = job.temp_dir
                    code = 200
                    payload = {"deleted": True}
                else:
                    code = 202
                    payload = {"deleted": False, "status": "cancelling"}
        if temp_to_delete is not None:
            shutil.rmtree(temp_to_delete, ignore_errors=True)
        return code, payload

    def _cleanup_expired_jobs(self) -> None:
        now = time.monotonic()
        expired_dirs: List[Path] = []
        with self._lock:
            to_remove = [
                jid
                for jid, job in self._jobs.items()
                if job.status in _TERMINAL_STATUSES
                and job.finished_at is not None
                and (now - job.finished_at) >= self.job_ttl_sec
            ]
            for jid in to_remove:
                expired_dirs.append(self._jobs.pop(jid).temp_dir)
        for tdir in expired_dirs:
            shutil.rmtree(tdir, ignore_errors=True)

    def _create_engine(self, base_cfg: AppConfig) -> Any:
        if self._engine_factory is not None:
            return self._engine_factory(base_cfg)
        from .sw_engine import SolidWorksEngine

        return SolidWorksEngine(base_cfg, manage_com=False)

    def _run_sta_worker(self, worker_id: int = 1) -> None:
        try:
            import pythoncom as _pythoncom
        except ImportError:
            _pythoncom = None

        com_initialized = False
        if _pythoncom is not None:
            _pythoncom.CoInitialize()
            com_initialized = True

        engine: Any = None
        try:
            base_cfg = AppConfig.load()
            base_cfg.sw_headless_mode = self.headless
            base_cfg.sw_parallel_workers = self.parallel
            if self.parallel > 1 and self._engine_factory is None:
                base_cfg.sw_launch_policy = "spawn_dedicated"
            engine = self._create_engine(base_cfg)

            while True:
                self._cleanup_expired_jobs()
                job: Optional[_RemoteJob] = None
                with self._cond:
                    while not self._queue and not self._stop_flag:
                        self._cond.wait(timeout=0.5)
                    if self._stop_flag:
                        break
                    while self._queue:
                        cand_id = self._queue.popleft()
                        cand = self._jobs.get(cand_id)
                        if cand is None or cand.status != "queued":
                            continue
                        if cand.cancel_event.is_set():
                            cand.status = "cancelled"
                            cand.finished_at = time.monotonic()
                            continue
                        cand.status = "running"
                        self._running_job_ids.add(cand_id)
                        job = cand
                        break
                if job is None:
                    continue

                self._execute_single_job(engine, base_cfg, job, worker_id=worker_id)
        finally:
            try:
                _safe_shutdown_engine(engine)
            finally:
                with self._lock:
                    self._worker_sw_connected.pop(worker_id, None)
                    self._worker_sw_messages.pop(worker_id, None)
                    self._worker_sw_pids.pop(worker_id, None)
                    self._sw_connected = any(self._worker_sw_connected.values())
                if com_initialized and _pythoncom is not None:
                    try:
                        _pythoncom.CoUninitialize()
                    except Exception as exc:
                        logger.debug("RemoteSW STA-%d CoUninitialize error: %s", worker_id, exc)

    def _execute_single_job(
        self,
        engine: Any,
        base_cfg: AppConfig,
        job: _RemoteJob,
        *,
        worker_id: int = 1,
    ) -> None:
        def _append_log(msg: str) -> None:
            text = str(msg)
            with self._lock:
                if job.job_id in self._jobs:
                    job.logs.append(text)

        delete_dir_after = False
        try:
            out_dir = job.temp_dir / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            cfg_overrides: Dict[str, Any] = {
                "output_dir": str(out_dir),
                "parts_output_dir": "",
                "drawings_output_dir": "",
                "sw_headless_mode": self.headless,
            }
            cfg_overrides.update(job.export_options)
            job_cfg = dataclasses.replace(base_cfg, **cfg_overrides)
            engine.cfg = job_cfg

            # Lazy-connect this worker's SW engine if it exposes connect() and is not connected yet.
            with self._lock:
                need_connect = not self._worker_sw_connected.get(worker_id, False)
                avoid_pids: Optional[Set[int]] = (
                    {pid for wid, pid in self._worker_sw_pids.items() if wid != worker_id}
                    if self.parallel > 1
                    else None
                )
            if need_connect and callable(getattr(engine, "connect", None)):
                ok, conn_msg = _call_engine_connect(engine, avoid_pids=avoid_pids)
                cand_pid = _valid_pid(getattr(engine, "connected_pid", None))
                pid_collision = False
                with self._lock:
                    other_pids = {
                        pid for wid, pid in self._worker_sw_pids.items() if wid != worker_id
                    }
                    if ok and cand_pid is not None and cand_pid in other_pids:
                        pid_collision = True
                        self._worker_sw_connected[worker_id] = False
                        self._worker_sw_pids.pop(worker_id, None)
                        msg_coll = (
                            f"SolidWorks 实例 PID={cand_pid} 已被其他并发槽占用，拒绝共享实例"
                        )
                        self._worker_sw_messages[worker_id] = msg_coll
                        self._sw_connected = any(self._worker_sw_connected.values())
                        self._sw_message = msg_coll
                    else:
                        self._worker_sw_connected[worker_id] = bool(ok)
                        if ok and cand_pid is not None:
                            self._worker_sw_pids[worker_id] = cand_pid
                        else:
                            self._worker_sw_pids.pop(worker_id, None)
                        self._worker_sw_messages[worker_id] = str(conn_msg)
                        self._sw_connected = any(self._worker_sw_connected.values())
                        self._sw_message = str(conn_msg)
                if pid_collision:
                    _safe_shutdown_engine(engine, close_owned_sw=False)
                    raise RuntimeError(
                        f"远程 SolidWorks 并发隔离失败：实例 PID={cand_pid} 已被其他工作线程占用"
                    )
                if not ok:
                    raise RuntimeError(f"远程 SolidWorks 连接失败: {conn_msg}")

            if job.cancel_event.is_set():
                raise RuntimeError("建模任务已被用户取消。")

            def _job_log_cb(msg: str) -> None:
                _append_log(msg)
                if job.cancel_event.is_set():
                    raise RuntimeError("建模任务已被用户取消。")

            if job.repair_mode == "reannotate_2d" and job.existing_part_path and os.path.isfile(job.existing_part_path):
                _out_root, _parts_dir, drws_dir, prev_dir, base_name, prev_suffix = _resolve_output_subdirs(
                    job_cfg, job.spec, preview_tag=job.preview_tag
                )
                drws_dir.mkdir(parents=True, exist_ok=True)
                prev_dir.mkdir(parents=True, exist_ok=True)
                out_drw = str(drws_dir / f"{base_name}.SLDDRW") if job_cfg.export_slddrw else ""
                out_pdf = str(drws_dir / f"{base_name}.pdf") if job_cfg.export_pdf else ""
                out_dwg = str(drws_dir / f"{base_name}.dwg") if job_cfg.export_dwg else ""
                need_drw = bool(job_cfg.export_slddrw or job_cfg.export_pdf or job_cfg.export_dwg)
                prev_drw = str(prev_dir / f"{base_name}{prev_suffix}_drw.png") if need_drw else ""
                _append_log(f"正在仅重出 2D 工程图: {Path(job.existing_part_path).name}")
                out = _call_engine_reannotate(
                    engine,
                    job.existing_part_path,
                    job.spec,
                    out_drw,
                    out_pdf,
                    out_dwg,
                    prev_drw,
                    _job_log_cb,
                )
            else:
                out = _call_engine_build(
                    engine,
                    job.spec,
                    custom_script=job.custom_script,
                    source_dxf_path=job.source_dxf_path,
                    log_cb=_job_log_cb,
                    output_subdir="",
                    preview_tag=job.preview_tag,
                )

            if job.cancel_event.is_set():
                raise RuntimeError("建模任务已被用户取消。")

            # Collect artifact files with strictly validated basenames.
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
            with self._lock:
                job.artifacts = artifacts
                job.result = result_meta
                job.status = "completed"
                job.finished_at = time.monotonic()
                self._completed_count += 1
                if job.delete_on_finish:
                    self._jobs.pop(job.job_id, None)
                    delete_dir_after = True
        except Exception as exc:
            cancelled = job.cancel_event.is_set()
            with self._lock:
                job.finished_at = time.monotonic()
                if cancelled:
                    job.status = "cancelled"
                    job.error = "建模任务已被用户取消。"
                    job.error_type = "Cancelled"
                elif isinstance(exc, CustomScriptExecutionError):
                    job.status = "failed"
                    job.error = str(exc)
                    job.error_type = "CustomScriptExecutionError"
                    self._failed_count += 1
                else:
                    job.status = "failed"
                    job.error = str(exc)
                    job.error_type = type(exc).__name__
                    self._failed_count += 1
                if job.delete_on_finish:
                    self._jobs.pop(job.job_id, None)
                    delete_dir_after = True
        finally:
            with self._cond:
                self._running_job_ids.discard(job.job_id)
                self._cond.notify_all()
            if delete_dir_after:
                shutil.rmtree(job.temp_dir, ignore_errors=True)


class RemoteSWClient:
    """HTTP client dispatching SolidWorks builds to a RemoteSWModelingServer."""

    def __init__(self, cfg: AppConfig, *, poll_interval: float = 0.4) -> None:
        self.cfg = dataclasses.replace(cfg)
        self.base_url = validate_remote_url(self.cfg.sw_remote_url, require_non_empty=False)
        self.token = str(self.cfg.sw_remote_token or "").strip()
        self.timeout_sec = max(30, min(3600, int(self.cfg.sw_remote_timeout_sec or 600)))
        self._poll_interval = max(0.02, float(poll_interval))
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _require_url(self) -> str:
        return validate_remote_url(self.base_url, require_non_empty=True)

    def _headers(self, *, content_type: Optional[str] = None) -> Dict[str, str]:
        hdrs: Dict[str, str] = {}
        if content_type:
            hdrs["Content-Type"] = content_type
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        return hdrs

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        timeout: float = 15.0,
        max_bytes: int = MAX_REQUEST_BYTES,
    ) -> Tuple[int, bytes]:
        url = f"{self._require_url()}{path}"
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(content_type=content_type),
            method=method,
        )
        try:
            with self._opener.open(req, timeout=max(0.5, float(timeout))) as resp:
                status = int(getattr(resp, "status", 200))
                chunks: List[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError(f"远程建模机响应体超过上限 ({max_bytes // (1024 * 1024)} MB)")
                    chunks.append(chunk)
                return status, b"".join(chunks)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                raw = exc.read(4096)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and parsed.get("error"):
                    err_body = str(parsed["error"])
            except Exception:
                err_body = ""
            detail = err_body or exc.reason or f"HTTP {exc.code}"
            raise RuntimeError(f"远程 SW 建模机请求失败 (HTTP {exc.code}): {detail}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"无法连接远程 SW 建模机 ({self.base_url}): {exc.reason}") from None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> Tuple[int, Dict[str, Any]]:
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        ctype = "application/json; charset=utf-8" if payload is not None else None
        status, raw = self._request_bytes(
            method, path, body=body, content_type=ctype, timeout=timeout, max_bytes=max_bytes
        )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("远程 SW 建模机返回了无效的 JSON 响应") from exc
        if not isinstance(data, dict):
            raise RuntimeError("远程 SW 建模机返回了非对象 JSON 响应")
        return status, data

    def check_health_detailed(self, timeout: float = 8.0) -> Tuple[bool, str, Dict[str, Any]]:
        t0 = time.perf_counter()
        try:
            _status, data = self._request_json("GET", "/api/v1/health", timeout=timeout)
        except ValueError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return False, str(exc), {"latency_ms": latency_ms}
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return False, f"远程 SW 建模机不可达: {exc}", {"latency_ms": latency_ms}
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if not data.get("ok"):
            sw_msg = str(data.get("sw_message", "unknown"))
            return (
                False,
                f"远程 SW 建模机状态异常: {sw_msg}",
                {"latency_ms": latency_ms, "sw_message": sw_msg},
            )
        queued = int(data.get("queued_count", data.get("queued_jobs", 0)) or 0)
        running = int(
            data.get("running_count", data.get("running_jobs", 1 if data.get("busy") else 0)) or 0
        )
        parallel = int(data.get("parallel", 1) or 1)
        completed = int(data.get("completed_count", data.get("completed_jobs", 0)) or 0)
        failed = int(data.get("failed_count", data.get("failed_jobs", 0)) or 0)
        telemetry: Dict[str, Any] = {
            "hostname": str(data.get("hostname") or self.base_url),
            "app_version": str(data.get("app_version") or ""),
            "sw_connected": bool(data.get("sw_connected", False)),
            "sw_message": str(data.get("sw_message") or ""),
            "queued_count": queued,
            "running_count": running,
            "parallel": parallel,
            "completed_count": completed,
            "failed_count": failed,
            "latency_ms": latency_ms,
        }
        host = telemetry["hostname"]
        ver = telemetry["app_version"]
        sw_state = "SW已连接" if telemetry["sw_connected"] else "SW待按需连接"
        busy = "忙碌" if (data.get("busy") or running > 0) else "空闲"
        return True, f"远程 SW 建模机: {host} (v{ver}, {sw_state}, {busy})", telemetry

    def check_health(self, timeout: float = 8.0) -> Tuple[bool, str]:
        ok, msg, _telemetry = self.check_health_detailed(timeout=timeout)
        return ok, msg

    def list_jobs(self, timeout: float = 10.0) -> List[Dict[str, Any]]:
        """Fetch safe job summary metadata from GET /api/v1/jobs."""
        _status, data = self._request_json("GET", "/api/v1/jobs", timeout=timeout)
        raw_jobs = data.get("jobs")
        if not isinstance(raw_jobs, list):
            raise RuntimeError("远程 SW 建模机返回的 jobs 字段格式无效")
        return [dict(item) for item in raw_jobs if isinstance(item, dict)]

    def ingest_dwg(
        self,
        dwg_path: str | Path,
        cache_dir: str | Path,
        *,
        timeout: float = 120.0,
    ) -> Any:
        """Send a local .dwg to POST /api/v1/ingest/dwg and atomically cache returned .dxf/.png."""
        from .cad_ingest import IngestResult

        src = Path(dwg_path)
        if not src.is_file():
            raise FileNotFoundError(f"DWG 文件不存在: {src}")
        safe_filename = validate_safe_basename(src.name)
        if not safe_filename.lower().endswith(".dwg"):
            raise ValueError(f"仅支持 .dwg 文件转码: {safe_filename}")
        file_size = src.stat().st_size
        estimated_req_bytes = ((file_size + 2) // 3) * 4 + len(safe_filename) + 128
        if estimated_req_bytes > MAX_REQUEST_BYTES:
            raise ValueError(f"DWG 请求体超过上限 ({MAX_REQUEST_BYTES // (1024 * 1024)} MB)")
        raw_bytes = src.read_bytes()
        b64_content = base64.b64encode(raw_bytes).decode("ascii")
        req_payload = {"filename": safe_filename, "content_b64": b64_content}

        _status, data = self._request_json(
            "POST",
            "/api/v1/ingest/dwg",
            payload=req_payload,
            timeout=timeout,
            max_bytes=MAX_REQUEST_BYTES,
        )
        if not data.get("ok"):
            raise RuntimeError(str(data.get("error") or "远程 DWG 转码失败"))

        cache_root = Path(cache_dir)
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_resolved = cache_root.resolve()

        dxf_out_str = ""
        dxf_name_raw = str(data.get("dxf_name") or "").strip()
        dxf_b64_raw = str(data.get("dxf_b64") or "").strip()
        if dxf_name_raw and dxf_b64_raw:
            safe_dxf_name = validate_safe_basename(dxf_name_raw)
            if not safe_dxf_name.lower().endswith(".dxf"):
                raise ValueError(f"远程返回的 DXF 文件名必须为 .dxf: {safe_dxf_name!r}")
            dxf_bytes = _decode_strict_b64(dxf_b64_raw, "dxf_b64")
            if len(dxf_bytes) > MAX_REQUEST_BYTES:
                raise ValueError("远程返回的 DXF 数据超过安全上限")
            raw_dest_dxf = cache_root / safe_dxf_name
            if raw_dest_dxf.is_symlink():
                raise ValueError(f"拒绝写入符号链接目标: {safe_dxf_name!r}")
            dest_dxf = raw_dest_dxf.resolve()
            if not dest_dxf.is_relative_to(cache_resolved):
                raise ValueError("远程返回的 DXF 路径越界")
            _atomic_write_bytes(dest_dxf, dxf_bytes)
            dxf_out_str = str(dest_dxf)

        png_out_str = ""
        png_b64_raw = str(data.get("render_png_b64") or "").strip()
        if png_b64_raw:
            png_bytes = _decode_strict_b64(png_b64_raw, "render_png_b64")
            if len(png_bytes) > MAX_REQUEST_BYTES:
                raise ValueError("远程返回的渲染 PNG 数据超过安全上限")
            png_name = validate_safe_basename(sanitize_filename(f"{src.stem}_render.png"))
            raw_dest_png = cache_root / png_name
            if raw_dest_png.is_symlink():
                raise ValueError(f"拒绝写入符号链接目标: {png_name!r}")
            dest_png = raw_dest_png.resolve()
            if not dest_png.is_relative_to(cache_resolved):
                raise ValueError("渲染 PNG 缓存路径越界")
            _atomic_write_bytes(dest_png, png_bytes)
            png_out_str = str(dest_png)

        raw_attrs = data.get("title_block_attrs")
        title_attrs: Dict[str, str] = (
            {str(k): str(v) for k, v in raw_attrs.items()}
            if isinstance(raw_attrs, dict)
            else {}
        )
        return IngestResult(
            source_path=str(src.resolve()),
            render_png_path=png_out_str,
            source_kind="dwg",
            dxf_path=dxf_out_str,
            has_splines=bool(data.get("has_splines", False)),
            spline_count=int(data.get("spline_count", 0) or 0),
            vector_summary=str(data.get("vector_summary") or ""),
            title_block_attrs=title_attrs,
        )

    def _extract_artifacts_zip(
        self,
        zip_bytes: bytes,
        cfg: AppConfig,
        spec: BlueprintSpec,
        *,
        output_subdir: str,
        preview_tag: str,
        repair_mode: str,
        existing_part_path: str,
        source_path: str = "",
    ) -> Dict[str, str]:
        _out_root, parts_dir, drws_dir, prev_dir, base_name, prev_suffix = _resolve_output_subdirs(
            cfg,
            spec,
            output_subdir=output_subdir,
            preview_tag=preview_tag,
            source_path=source_path,
        )
        need_keep_prt = bool(cfg.export_sldprt or cfg.export_slddrw)
        dest_by_role: Dict[str, Path] = {
            "part": (parts_dir / f"{base_name}.SLDPRT")
            if need_keep_prt
            else (prev_dir / f"_tmp_{base_name}{prev_suffix}.SLDPRT"),
            "step": parts_dir / f"{base_name}.STEP",
            "drawing": drws_dir / f"{base_name}.SLDDRW",
            "pdf": drws_dir / f"{base_name}.pdf",
            "dwg": drws_dir / f"{base_name}.dwg",
            "stl_preview": prev_dir / f"{base_name}{prev_suffix}_preview.stl",
            "preview_3d": prev_dir / f"{base_name}{prev_suffix}_3d.png",
            "preview_3d_back": prev_dir / f"{base_name}{prev_suffix}_3d_back.png",
            "preview_drw": prev_dir / f"{base_name}{prev_suffix}_drw.png",
        }

        written: Dict[str, str] = {}
        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
                infos = zf.infolist()
                total_declared = 0
                for info in infos:
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError(f"artifacts.zip 包含非法符号链接条目: {info.filename!r}")
                    validate_safe_basename(info.filename)
                    total_declared += max(0, int(info.file_size))
                    if total_declared > MAX_ZIP_EXTRACT_BYTES:
                        raise ValueError("artifacts.zip 解压总大小超过安全上限 (250 MB)")

                if "manifest.json" not in zf.namelist():
                    raise ValueError("artifacts.zip 缺少 manifest.json")
                manifest_raw = zf.read("manifest.json")
                if len(manifest_raw) > 1024 * 1024:
                    raise ValueError("manifest.json 大小超出限制")
                manifest = json.loads(manifest_raw.decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest.json 格式无效")

                total_read = len(manifest_raw)
                name_to_info = {info.filename: info for info in infos}
                for role, member_name in manifest.items():
                    if role not in dest_by_role:
                        continue
                    safe_member = validate_safe_basename(str(member_name))
                    if safe_member not in name_to_info:
                        continue
                    info = name_to_info[safe_member]
                    with zf.open(info, "r") as src:
                        chunks: List[bytes] = []
                        while True:
                            chunk = src.read(65536)
                            if not chunk:
                                break
                            total_read += len(chunk)
                            if total_read > MAX_ZIP_EXTRACT_BYTES:
                                raise ValueError("artifacts.zip 实际解压数据超过安全上限 (250 MB)")
                            chunks.append(chunk)
                    data = b"".join(chunks)
                    dest = dest_by_role[role]
                    _atomic_write_bytes(dest, data)
                    written[role] = str(dest)
        except zipfile.BadZipFile as exc:
            raise RuntimeError("远程 SW 建模机返回的 artifacts.zip 已损坏") from exc

        if repair_mode == "reannotate_2d" and existing_part_path and "part" not in written:
            written["part"] = existing_part_path
        return written

    def build_part_and_drawing(
        self,
        cfg: AppConfig,
        spec: BlueprintSpec,
        *,
        custom_script: str = "",
        source_dxf_path: str = "",
        log_cb: Optional[Callable[[str], None]] = None,
        output_subdir: str = "",
        preview_tag: str = "",
        repair_mode: str = "rebuild_3d",
        existing_part_path: str = "",
        cancel_event: Optional[threading.Event] = None,
        source_path: str = "",
    ) -> BuildOutput:
        self._require_url()
        eff_timeout = max(30, min(3600, int(cfg.sw_remote_timeout_sec or self.timeout_sec)))
        deadline = time.monotonic() + eff_timeout

        payload: Dict[str, Any] = {
            "spec": spec.model_dump(mode="json"),
            "custom_script": custom_script or "",
            "repair_mode": "reannotate_2d" if repair_mode == "reannotate_2d" else "rebuild_3d",
            "preview_tag": preview_tag or "",
            "export_options": {
                "export_sldprt": bool(cfg.export_sldprt),
                "export_step": bool(cfg.export_step),
                "export_slddrw": bool(cfg.export_slddrw),
                "export_pdf": bool(cfg.export_pdf),
                "export_dwg": bool(cfg.export_dwg),
                "export_stl_preview": bool(cfg.export_stl_preview),
                "machine_model_default": str(cfg.machine_model_default or ""),
                "sw_headless_mode": bool(cfg.sw_headless_mode),
                "sw_hide_documents": bool(cfg.sw_hide_documents),
                "sw_export_previews_in_headless": bool(cfg.sw_export_previews_in_headless),
                "use_type_subfolders": bool(cfg.use_type_subfolders),
            },
        }

        if source_dxf_path and os.path.isfile(source_dxf_path):
            dxf_file = Path(source_dxf_path)
            payload["source_dxf_name"] = validate_safe_basename(sanitize_filename(dxf_file.name))
            payload["source_dxf_b64"] = base64.b64encode(dxf_file.read_bytes()).decode("ascii")

        if (
            repair_mode == "reannotate_2d"
            and existing_part_path
            and os.path.isfile(existing_part_path)
        ):
            prt_file = Path(existing_part_path)
            payload["existing_part_name"] = validate_safe_basename(sanitize_filename(prt_file.name))
            payload["existing_part_b64"] = base64.b64encode(prt_file.read_bytes()).decode("ascii")

        def _emit(line: str) -> None:
            if log_cb is not None:
                log_cb(f"[远程SW] {line}")

        _emit(f"正在向 {self.base_url} 提交建模任务...")
        _status, sub_resp = self._request_json(
            "POST",
            "/api/v1/jobs",
            payload=payload,
            timeout=min(60.0, max(10.0, eff_timeout)),
        )
        job_id = str(sub_resp.get("job_id") or "").strip()
        if not JOB_ID_RE.match(job_id):
            raise RuntimeError("远程 SW 建模机未返回有效的 job_id")

        log_offset = 0
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        self._request_json("POST", f"/api/v1/jobs/{job_id}/cancel", timeout=5.0)
                    except Exception:
                        pass
                    raise RuntimeError("建模任务已被用户取消。")
                if time.monotonic() >= deadline:
                    try:
                        self._request_json("POST", f"/api/v1/jobs/{job_id}/cancel", timeout=5.0)
                    except Exception:
                        pass
                    raise RuntimeError(f"远程 SW 建模超时 (>{eff_timeout}s)")

                poll_timeout = min(15.0, max(2.0, deadline - time.monotonic()))
                _st, st_resp = self._request_json(
                    "GET",
                    f"/api/v1/jobs/{job_id}?log_offset={log_offset}",
                    timeout=poll_timeout,
                )
                for line in st_resp.get("logs") or []:
                    _emit(str(line))
                next_off = st_resp.get("next_log_offset")
                if isinstance(next_off, int) and next_off >= log_offset:
                    log_offset = next_off

                job_status = str(st_resp.get("status") or "")
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        self._request_json("POST", f"/api/v1/jobs/{job_id}/cancel", timeout=5.0)
                    except Exception:
                        pass
                    raise RuntimeError("建模任务已被用户取消。")
                if job_status == "completed":
                    result_meta = st_resp.get("result") or {}
                    break
                if job_status == "cancelled":
                    raise RuntimeError("建模任务已被用户取消。")
                if job_status == "failed":
                    err_msg = str(st_resp.get("error") or "远程 SW 建模失败")
                    err_type = str(st_resp.get("error_type") or "")
                    if err_type == "CustomScriptExecutionError":
                        raise CustomScriptExecutionError(err_msg)
                    raise RuntimeError(err_msg)

                if cancel_event is not None:
                    cancel_event.wait(timeout=self._poll_interval)
                else:
                    time.sleep(self._poll_interval)

            _emit("建模完成，正在下载结果文件...")
            dl_timeout = min(120.0, max(10.0, deadline - time.monotonic()))
            _zst, zip_bytes = self._request_bytes(
                "GET",
                f"/api/v1/jobs/{job_id}/artifacts.zip",
                timeout=dl_timeout,
                max_bytes=MAX_ZIP_RESPONSE_BYTES,
            )
            written = self._extract_artifacts_zip(
                zip_bytes,
                cfg,
                spec,
                output_subdir=output_subdir,
                preview_tag=preview_tag,
                repair_mode=repair_mode,
                existing_part_path=existing_part_path,
                source_path=source_path,
            )
            return BuildOutput(
                part_path=written.get("part", ""),
                step_path=written.get("step", ""),
                drawing_path=written.get("drawing", ""),
                pdf_path=written.get("pdf", ""),
                dwg_path=written.get("dwg", ""),
                stl_preview_path=written.get("stl_preview", ""),
                preview_3d_path=written.get("preview_3d", ""),
                preview_3d_back_path=written.get("preview_3d_back", ""),
                preview_drw_path=written.get("preview_drw", ""),
                calculated_mass_kg=float(result_meta.get("calculated_mass_kg", 0.0) or 0.0),
                features=list(result_meta.get("features") or []),
                log_lines=list(result_meta.get("log_lines") or []),
                failed_boss_count=int(result_meta.get("failed_boss_count", 0) or 0),
                failed_cut_count=int(result_meta.get("failed_cut_count", 0) or 0),
                failed_feature_details=list(result_meta.get("failed_feature_details") or []),
                unconsumed_sketch_count=int(result_meta.get("unconsumed_sketch_count", 0) or 0),
                drawing_only=bool(result_meta.get("drawing_only", False)),
            )
        finally:
            try:
                self._request_bytes("DELETE", f"/api/v1/jobs/{job_id}", timeout=5.0, max_bytes=65536)
            except Exception:
                pass


def _interactive_relay_login(
    relay_url: str,
    *,
    display_name: str,
    timeout_sec: float = 300.0,
) -> Tuple[str, Dict[str, Any]]:
    """Open Casdoor browser login via sw_relay and poll until token is issued."""
    import webbrowser

    from sw_server.relay_worker import CloudRelayClient

    client = CloudRelayClient(relay_url)
    start_data = client.start_login(
        device_name=display_name or socket.gethostname(),
        platform=sys.platform,
        role="node",
    )
    login_id = str(start_data.get("login_id") or "").strip()
    poll_secret = str(start_data.get("poll_secret") or "").strip()
    auth_url = str(start_data.get("auth_url") or "").strip()
    expires_in = float(start_data.get("expires_in") or timeout_sec)
    if not login_id or not poll_secret or not auth_url:
        raise RuntimeError("云端中继服务返回的登录启动参数不完整")

    sys.stdout.write(f"Opening browser for Casdoor login:\n  {auth_url}\n")
    sys.stdout.write("If the browser does not open automatically, copy the URL above.\n")
    sys.stdout.flush()
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    deadline = time.monotonic() + min(timeout_sec, max(30.0, expires_in))
    while time.monotonic() < deadline:
        res = client.poll_login(login_id, poll_secret)
        status = str(res.get("status") or "")
        if status == "completed":
            access_token = str(res.get("access_token") or "").strip()
            if not access_token:
                raise RuntimeError("登录已完成但未收到 access_token")
            user_info = res.get("user") if isinstance(res.get("user"), dict) else {}
            return access_token, user_info
        if status in ("expired", "consumed"):
            raise RuntimeError(f"登录会话状态异常: {status}")
        time.sleep(1.5)
    raise RuntimeError("Casdoor 登录超时，请重试。")


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def run_sw_server_cli(argv: List[str]) -> int:
    """CLI entrypoint for `--sw-server` headless remote SolidWorks modeling machine."""
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="bp2sw --sw-server",
        description="启动局域网远程 SolidWorks 建模机 HTTP 服务及可选云端中继节点",
    )
    parser.add_argument("--host", default="0.0.0.0", help="绑定地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=DEFAULT_SERVER_PORT, help="监听端口（默认 8765）")
    parser.add_argument("--token", default="", help="Bearer 认证密钥（非回环地址留空时自动生成）")
    parser.add_argument("--headless", action="store_true", help="启用 SolidWorks 无头静默模式")
    parser.add_argument("--parallel", type=int, default=1, help="并发建模实例数（1-4）")
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="显式允许非回环地址免密访问（仅限可信隔离内网）",
    )
    parser.add_argument("--relay-url", default="", help="云端中继服务地址（如 https://sw.oaktechz.com）")
    parser.add_argument("--relay-token", default="", help="云端中继 Bearer 令牌（留空则读缓存或环境变量）")
    parser.add_argument("--relay-login", action="store_true", help="通过浏览器执行 Casdoor 登录并缓存令牌")
    parser.add_argument("--node-name", default="", help="注册到云端中继的节点显示名称")
    parser.add_argument("--relay-only", action="store_true", help="仅运行出站云端中继工作线程，不监听局域网端口")
    args = parser.parse_args(argv)

    use_relay = bool(args.relay_url or args.relay_login or args.relay_only)
    server: Optional[RemoteSWModelingServer] = None
    relay_worker: Any = None

    if use_relay:
        from sw_server.relay_worker import (
            DEFAULT_RELAY_URL,
            OutboundRelayWorker,
            generate_default_node_id,
            load_relay_session,
            save_relay_session_atomic,
        )

        relay_url = validate_remote_url(args.relay_url or DEFAULT_RELAY_URL, require_non_empty=True)
        cached = load_relay_session()
        same_origin = str(cached.get("relay_url") or "").rstrip("/") == relay_url
        cached_token = str(cached.get("access_token") or "").strip() if same_origin else ""
        relay_token = str(args.relay_token or os.environ.get("SW_RELAY_TOKEN") or cached_token).strip()
        node_id = str(cached.get("node_id") or "").strip() if same_origin else ""
        if not node_id:
            node_id = generate_default_node_id()
        display_name = str(args.node_name or cached.get("display_name") or socket.gethostname()).strip()

        if args.relay_login or not relay_token:
            relay_token, user_info = _interactive_relay_login(
                relay_url,
                display_name=display_name,
            )
            save_relay_session_atomic(
                {
                    "relay_url": relay_url,
                    "access_token": relay_token,
                    "node_id": node_id,
                    "display_name": display_name,
                    "user": user_info,
                }
            )
            user_label = str(user_info.get("display_name") or user_info.get("user_id") or "")
            sys.stdout.write(f"Casdoor login succeeded ({user_label}). Session cached (0600).\n")
            sys.stdout.flush()

    if not args.relay_only:
        server = RemoteSWModelingServer(
            host=args.host,
            port=args.port,
            token=args.token,
            headless=bool(args.headless),
            parallel=int(args.parallel),
            allow_unauthenticated=bool(args.allow_unauthenticated),
        )
        bound_host, bound_port, eff_token = server.start_in_background()
        if int(args.parallel) > 1 and not bool(args.headless):
            sys.stdout.write(
                f"WARNING: --parallel {int(args.parallel)} requires --headless for isolated SolidWorks "
                f"instances; running with parallel={server.parallel}.\n"
            )
        display_host = get_local_lan_ip() if bound_host in ("0.0.0.0", "::") else bound_host
        sys.stdout.write(
            f"Remote SW Modeling Server listening on http://{display_host}:{bound_port} (bind={bound_host}:{bound_port})\n"
        )
        if eff_token and not args.token:
            sys.stdout.write(f"Auto-generated Bearer Token: {eff_token}\n")
        elif eff_token:
            sys.stdout.write("Bearer Token authentication enabled.\n")
        else:
            sys.stdout.write("WARNING: Authentication disabled.\n")

    if use_relay:
        relay_worker = OutboundRelayWorker(
            relay_url=relay_url,
            access_token=relay_token,
            node_id=node_id,
            display_name=display_name,
            headless=bool(args.headless),
            parallel=int(args.parallel),
            status_provider=server.status_snapshot if server is not None else None,
        )
        relay_worker.start()
        sys.stdout.write(
            f"Outbound Relay Worker started -> {relay_url} (node_id={node_id}, display_name={display_name})\n"
        )

    sys.stdout.write("Press Ctrl+C to stop.\n")
    sys.stdout.flush()

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        sys.stdout.write("\nStopping Remote SW Modeling Server...\n")
        sys.stdout.flush()
    finally:
        if relay_worker is not None:
            relay_worker.stop()
        if server is not None:
            server.stop()
    return 0
