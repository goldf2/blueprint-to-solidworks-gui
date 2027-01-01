"""Zero-Qt local headless HTTP bridge for the decoupled Studio macOS/desktop client."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, TypeVar

from bp2sw.cad_ingest import ALL_SUPPORTED_EXTS, RASTER_EXTS, ingest_source_file
from bp2sw.config import AppConfig
from bp2sw.image_utils import save_oriented_copy
from bp2sw.model_router import AUTO_MODEL_SENTINEL, normalize_model_setting
from bp2sw.physics_validator import validate_blueprint_spec
from bp2sw.schemas import BlueprintSpec, QAReport, is_non_part_spec
from bp2sw.sidecar import (
    OUTPUT_LAYOUTS,
    SIDECAR_SCHEMA_VERSION,
    SidecarArtifacts,
    SidecarDocument,
    SidecarModelingInfo,
    SidecarQAInfo,
    SidecarSourceInfo,
    compute_file_sha256,
    find_sidecar_for_source,
    read_sidecar,
    resolve_output_layout_paths,
    scan_blueprints_with_sidecars,
    verify_sidecar_freshness,
    write_sidecar_atomic,
)
from bp2sw.sw_remote import (
    JOB_ID_RE,
    RemoteSWClient,
    is_loopback_host,
    parse_pairing_payload,
    validate_remote_url,
)
from bp2sw.version import APP_VERSION

logger = logging.getLogger(__name__)

DEFAULT_STUDIO_CONFIG_PATH: Path = Path.home() / ".bp2sw_studio_config.json"
MAX_REQUEST_BYTES: int = 16 * 1024 * 1024  # 16 MB
MAX_MEDIA_FILE_BYTES: int = 100 * 1024 * 1024  # 100 MB
VALID_SW_EXECUTION_MODES: Tuple[str, ...] = ("local", "remote")
_ALLOWED_MEDIA_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".stl",
        ".pdf",
        ".svg",
        ".json",
    }
)
_MEDIA_CONTENT_TYPES: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".svg": "image/svg+xml",
    ".stl": "model/stl",
    ".pdf": "application/pdf",
    ".json": "application/json",
}
VALID_AI_ENGINES: Tuple[str, ...] = (
    "antigravity_cli",
    "codex_cli",
    "gemini_api",
    "openai_api",
)
VALID_REPAIR_MODES: Tuple[str, ...] = ("rebuild_3d", "reannotate_2d")
_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
_SECRET_CONFIG_FIELDS = frozenset({"sw_remote_token", "gemini_api_key", "openai_api_key"})
_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_MAX_JOB_RECORDS = 512

_T = TypeVar("_T")
JobKind = Literal["analyze", "build", "qa"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
AgentFactory = Callable[[AppConfig], Any]
SWClientFactory = Callable[[AppConfig], Any]
LocalSWEngineFactory = Callable[[AppConfig], Any]


def default_studio_sw_mode() -> str:
    """Return the default SolidWorks execution mode for the current OS."""
    return "local" if sys.platform == "win32" else "remote"


class _BridgeHttpError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)


_ARTIFACT_FIELDS: Tuple[str, ...] = (
    "part",
    "step",
    "drawing",
    "pdf",
    "dwg",
    "stl_preview",
    "preview_3d",
    "preview_3d_back",
    "preview_drw",
    "upright_image",
    "dxf",
)

_BOOL_CONFIG_FIELDS: Tuple[str, ...] = (
    "export_sldprt",
    "export_step",
    "export_slddrw",
    "export_pdf",
    "export_dwg",
    "auto_qa_after_sw",
    "sw_headless_mode",
    "sw_close_on_exit",
)

_STR_CONFIG_FIELDS: Tuple[str, ...] = (
    "sw_execution_mode",
    "sw_remote_url",
    "sw_remote_token",
    "output_layout",
    "ai_engine",
    "model",
    "gemini_api_key",
    "openai_api_key",
    "openai_base_url",
    "agy_cli_path",
    "codex_cli_path",
)


def _reject_control_chars(value: str, field_name: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field_name} 包含非法控制字符或换行符")
    return value


def _clamp_timeout(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("sw_remote_timeout_sec 必须是整数")
    return max(30, min(3600, int(raw)))


def _task_id_for_source(source_path: Path) -> str:
    resolved = str(source_path.resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


def _infer_source_kind(source_path: Path) -> str:
    ext = source_path.suffix.lower()
    if ext in RASTER_EXTS:
        return "image"
    if ext in (".wmf", ".emf"):
        return "wmf"
    return ext.lstrip(".")


def _to_posix_relpath(target: Path, base_dir: Path) -> str:
    rel = os.path.relpath(str(target.resolve()), str(base_dir.resolve()))
    return rel.replace("\\", "/")


def _safe_resolve_under(base_dir: Path, rel_path: str) -> str:
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        return ""
    if (
        PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or bool(PureWindowsPath(raw).drive)
    ):
        return ""
    parts = [p for p in raw.replace("\\", "/").split("/") if p and p != "."]
    if not parts or ".." in parts:
        return ""
    try:
        base_resolved = base_dir.resolve()
        cand = (base_resolved / PurePosixPath(*parts)).resolve()
    except OSError:
        return ""
    if not cand.is_relative_to(base_resolved):
        return ""
    return str(cand) if cand.is_file() else ""


def _move_file_atomic(src: Path, dst: Path, *, forbidden_target: Optional[Path] = None) -> Path:
    if forbidden_target is not None:
        if os.path.normcase(str(dst.resolve())) == os.path.normcase(str(forbidden_target.resolve())):
            raise RuntimeError(f"安全拦截：拒绝覆盖原始蓝图文件 {forbidden_target.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (
        dst.parent
        / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    try:
        shutil.copy2(str(src), str(tmp_path))
        with open(tmp_path, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(dst))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return dst


def _detect_executable(configured: str, probe_names: Tuple[str, ...]) -> str:
    cleaned = str(configured or "").strip()
    if cleaned:
        if os.path.isfile(cleaned):
            return cleaned
        found = shutil.which(cleaned)
        if found:
            return found
    for name in probe_names:
        found = shutil.which(name)
        if found:
            return found
    return ""


def _call_accepting_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = kwargs if has_var_kw else {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _safe_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _normalize_remote_health(raw: Dict[str, Any]) -> Dict[str, Any]:
    raw_parallel = raw.get("parallel", False)
    if isinstance(raw_parallel, bool):
        parallel_bool = raw_parallel
    elif isinstance(raw_parallel, int):
        parallel_bool = raw_parallel > 1
    else:
        parallel_bool = bool(raw_parallel)

    queued_jobs = _safe_int(raw.get("queued_jobs", raw.get("queued_count", 0)), 0)
    running_jobs = _safe_int(raw.get("running_jobs", raw.get("running_count", 0)), 0)
    busy = bool(raw.get("busy", running_jobs > 0))

    raw_caps = raw.get("capabilities")
    capabilities: Optional[Dict[str, Any]] = None
    if isinstance(raw_caps, dict):
        capabilities = {
            "stl_preview": bool(raw_caps.get("stl_preview", False)),
            "dwg_ingest": bool(raw_caps.get("dwg_ingest", False)),
            "parallel_max": _safe_int(raw_caps.get("parallel_max", 1), 1),
            "relay_ready": bool(raw_caps.get("relay_ready", False)),
        }

    return {
        "ok": bool(raw.get("ok", True)),
        "app_version": str(raw.get("app_version") or ""),
        "protocol_version": str(raw.get("protocol_version") or ""),
        "server_mode": str(raw.get("server_mode") or ""),
        "sw_connected": bool(raw.get("sw_connected", False)),
        "sw_message": str(raw.get("sw_message") or ""),
        "busy": busy,
        "parallel": parallel_bool,
        "queued_jobs": queued_jobs,
        "running_jobs": running_jobs,
        "hostname": str(raw.get("hostname") or ""),
        "capabilities": capabilities,
    }


def _compute_mass_diff_pct(
    calculated_kg: float,
    theoretical_kg: float,
) -> Optional[float]:
    if calculated_kg > 0.0 and theoretical_kg > 0.0:
        return round((calculated_kg - theoretical_kg) / theoretical_kg * 100.0, 2)
    return None


@dataclass
class StudioConfig:
    sw_execution_mode: str = field(default_factory=default_studio_sw_mode)
    sw_headless_mode: bool = True
    sw_close_on_exit: bool = False
    sw_remote_url: str = ""
    sw_remote_token: str = ""
    sw_remote_timeout_sec: int = 600
    output_layout: str = "per_file_folder"
    export_sldprt: bool = True
    export_step: bool = True
    export_slddrw: bool = True
    export_pdf: bool = True
    export_dwg: bool = False
    ai_engine: str = "antigravity_cli"
    model: str = AUTO_MODEL_SENTINEL
    gemini_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = _DEFAULT_OPENAI_BASE_URL
    agy_cli_path: str = ""
    codex_cli_path: str = ""
    auto_qa_after_sw: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    def apply_updates(self, updates: Dict[str, Any]) -> "StudioConfig":
        """Validate and return a new StudioConfig with partial/full updates applied."""
        if not isinstance(updates, dict):
            raise ValueError("配置更新请求必须是 JSON 对象")
        data = self.to_dict()

        for key in _BOOL_CONFIG_FIELDS:
            if key in updates:
                val = updates[key]
                if not isinstance(val, bool):
                    raise ValueError(f"字段 {key} 必须是布尔值")
                data[key] = val

        for key in _STR_CONFIG_FIELDS:
            if key in updates:
                val = updates[key]
                if not isinstance(val, str):
                    raise ValueError(f"字段 {key} 必须是字符串")
                _reject_control_chars(val, key)
                data[key] = val.strip()

        if "sw_remote_timeout_sec" in updates:
            data["sw_remote_timeout_sec"] = _clamp_timeout(updates["sw_remote_timeout_sec"])

        if data["sw_execution_mode"] not in VALID_SW_EXECUTION_MODES:
            raise ValueError(
                f"不支持的 sw_execution_mode: {data['sw_execution_mode']!r}（可选: {VALID_SW_EXECUTION_MODES}）"
            )

        if data["output_layout"] not in OUTPUT_LAYOUTS:
            raise ValueError(
                f"不支持的 output_layout: {data['output_layout']!r}（可选: {OUTPUT_LAYOUTS}）"
            )

        data["sw_remote_url"] = validate_remote_url(
            data["sw_remote_url"], require_non_empty=False
        )

        if data["openai_base_url"]:
            data["openai_base_url"] = validate_remote_url(
                data["openai_base_url"], require_non_empty=False
            )
        else:
            data["openai_base_url"] = _DEFAULT_OPENAI_BASE_URL

        if data["ai_engine"] not in VALID_AI_ENGINES:
            raise ValueError(
                f"不支持的 ai_engine: {data['ai_engine']!r}（可选: {VALID_AI_ENGINES}）"
            )

        if data["model"]:
            data["model"] = normalize_model_setting(data["model"])

        return StudioConfig(**data)


def load_studio_config(config_path: Path) -> StudioConfig:
    """Load StudioConfig from JSON file, returning defaults if file does not exist."""
    path = Path(config_path)
    if not path.is_file():
        return StudioConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Studio 配置文件必须是 JSON 对象: {path}")
    allowed = set(StudioConfig().to_dict().keys())
    filtered = {k: v for k, v in raw.items() if k in allowed}
    return StudioConfig().apply_updates(filtered)


def save_studio_config_atomic(config_path: Path, cfg: StudioConfig) -> Path:
    """Atomically persist StudioConfig JSON with POSIX mode 0600."""
    target = Path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2)
    tmp_path = (
        target.parent
        / f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    try:
        fd = os.open(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8", newline="")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(target))
        if os.name == "posix":
            os.chmod(str(target), 0o600)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def build_app_config(
    cfg: StudioConfig,
    *,
    output_dir: Path,
    export_stl_preview: bool = False,
) -> AppConfig:
    """Construct a decoupled AppConfig from StudioConfig without reading workbench config."""
    model_val = normalize_model_setting(cfg.model) if cfg.model else AUTO_MODEL_SENTINEL
    return AppConfig(
        ai_engine=cfg.ai_engine,
        agy_cli_path=cfg.agy_cli_path or "agy",
        agy_model=model_val,
        gemini_api_key=cfg.gemini_api_key,
        gemini_model=model_val,
        qa_model=model_val,
        openai_api_key=cfg.openai_api_key,
        openai_base_url=cfg.openai_base_url or _DEFAULT_OPENAI_BASE_URL,
        openai_model=model_val,
        codex_cli_path=cfg.codex_cli_path or "codex",
        codex_model=model_val,
        output_dir=str(output_dir),
        use_type_subfolders=False,
        export_sldprt=bool(cfg.export_sldprt),
        export_step=bool(cfg.export_step),
        export_slddrw=bool(cfg.export_slddrw),
        export_pdf=bool(cfg.export_pdf),
        export_dwg=bool(cfg.export_dwg),
        export_stl_preview=bool(export_stl_preview),
        auto_qa_after_sw=bool(cfg.auto_qa_after_sw),
        sw_execution_mode=cfg.sw_execution_mode,
        sw_headless_mode=bool(cfg.sw_headless_mode),
        sw_close_on_exit=bool(cfg.sw_close_on_exit),
        sw_remote_url=cfg.sw_remote_url,
        sw_remote_token=cfg.sw_remote_token,
        sw_remote_timeout_sec=int(cfg.sw_remote_timeout_sec),
    )


def _default_agent_factory(app_cfg: AppConfig) -> Any:
    engine = (app_cfg.ai_engine or "").strip().lower()
    if engine == "antigravity_cli":
        from bp2sw.antigravity_agent import AntigravityCLIAgent

        return AntigravityCLIAgent(app_cfg, ignore_global_cancel=True)
    if engine == "codex_cli":
        from bp2sw.openai_agent import CodexCLIAgent

        return CodexCLIAgent(app_cfg, ignore_global_cancel=True)
    if engine == "gemini_api":
        from bp2sw.gemini_agent import GeminiBlueprintAgent

        return GeminiBlueprintAgent(app_cfg)
    if engine == "openai_api":
        from bp2sw.openai_agent import OpenAICompatibleAgent

        return OpenAICompatibleAgent(app_cfg)
    raise ValueError(f"不支持的 AI 引擎: {app_cfg.ai_engine!r}")


def _default_sw_client_factory(app_cfg: AppConfig) -> RemoteSWClient:
    return RemoteSWClient(app_cfg)


def _default_local_sw_engine_factory(app_cfg: AppConfig) -> Any:
    from bp2sw.sw_engine import SolidWorksEngine

    return SolidWorksEngine(app_cfg, manage_com=False)


def _normalize_qa_status(raw: str) -> str:
    val = str(raw or "").strip()
    low = val.lower()
    if low in ("passed", "pass") or val == "质检通过":
        return "质检通过"
    if low in ("failed", "fail") or val == "质检未通过":
        return "质检未通过"
    return val


def _normalize_modeling_status(raw: str) -> str:
    val = str(raw or "").strip()
    low = val.lower()
    if low in ("completed", "done") or val == "已完成":
        return "已完成"
    if low in ("failed", "error") or val == "失败":
        return "失败"
    return val


def _validate_existing_file(raw_path: Any, field_name: str = "source_path") -> Path:
    if not isinstance(raw_path, str):
        raise ValueError(f"{field_name} 必须是字符串")
    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError(f"{field_name} 不能为空")
    path = Path(cleaned)
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在: {cleaned}")
    return path.resolve()


@dataclass
class _StudioJob:
    job_id: str
    kind: JobKind
    source_path: str
    status: JobStatus = "queued"
    logs: List[str] = field(default_factory=list)
    error: str = ""
    task: Optional[Dict[str, Any]] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread: Optional[threading.Thread] = None


class _StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: "StudioBridgeServer",
    ) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)


def _make_handler_class() -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        @property
        def _owner(self) -> "StudioBridgeServer":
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
            auth_hdr = str(self.headers.get("Authorization") or "")
            parts = auth_hdr.split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                self._send_error_json(401, "未授权：缺少 Bearer Token")
                return False
            provided = parts[1].strip()
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                self._owner.token.encode("utf-8"),
            ):
                self._send_error_json(401, "未授权：Bearer Token 不正确")
                return False
            return True

        def _read_json_body(self, *, optional: bool = False) -> Optional[Dict[str, Any]]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                if optional:
                    return {}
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
                self._send_error_json(
                    413,
                    f"请求体超过上限 ({MAX_REQUEST_BYTES // (1024 * 1024)} MB)",
                )
                return None
            if content_len == 0:
                if optional:
                    return {}
                self._send_error_json(400, "请求体不能为空")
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
            try:
                data = json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_error_json(400, "请求体不是有效的 UTF-8 JSON")
                return None
            if not isinstance(data, dict):
                self._send_error_json(400, "请求体必须是 JSON 对象")
                return None
            return data

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/local/health":
                self._send_json(200, self._owner.health_payload())
                return

            if path == "/local/config":
                self._send_json(200, self._owner.get_config_dict())
                return

            if path == "/local/file":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                raw_paths = qs.get("path")
                if not raw_paths:
                    self._send_error_json(400, "缺少 path 查询参数")
                    return
                try:
                    resolved, content_type, file_size = self._owner._resolve_allowed_media_file(
                        raw_paths[0]
                    )
                    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(str(resolved), open_flags)
                    try:
                        fh = os.fdopen(fd, "rb")
                    except Exception:
                        os.close(fd)
                        raise
                except _BridgeHttpError as exc:
                    self._send_error_json(exc.status_code, exc.message)
                    return
                except FileNotFoundError:
                    self._send_error_json(404, "文件不存在")
                    return
                except OSError as exc:
                    self._send_error_json(403, f"无法读取文件: {exc}")
                    return
                with fh:
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(file_size))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    remaining = file_size
                    while remaining > 0:
                        chunk = fh.read(min(remaining, 65536))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return

            m_job = re.fullmatch(r"/local/jobs/([^/]+)", path)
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
                    self._send_error_json(404, "未找到指定任务")
                    return
                self._send_json(200, snap)
                return

            self._send_error_json(404, "接口不存在")

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            try:
                if path == "/local/config":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.update_config(body))
                    return

                if path == "/local/remote/pair":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.pair_remote(body))
                    return

                if path == "/local/remote/test":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.test_remote(body))
                    return

                if path == "/local/sw/local-test":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.test_local_sw())
                    return

                if path == "/local/workspace/scan":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.scan_workspace(body))
                    return

                if path == "/local/tasks/rotate":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.rotate_task(body))
                    return

                if path == "/local/tasks/spec":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.update_task_spec(body))
                    return

                if path == "/local/tasks/analyze":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(202, self._owner.submit_analyze_job(body))
                    return

                if path == "/local/tasks/build":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(202, self._owner.submit_build_job(body))
                    return

                if path == "/local/tasks/qa":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(202, self._owner.submit_qa_job(body))
                    return

                m_cancel = re.fullmatch(r"/local/jobs/([^/]+)/cancel", path)
                if m_cancel:
                    job_id = m_cancel.group(1)
                    if not JOB_ID_RE.match(job_id):
                        self._send_error_json(400, "无效的 job_id")
                        return
                    res = self._owner.cancel_job(job_id)
                    if res is None:
                        self._send_error_json(404, "未找到指定任务")
                        return
                    self._send_json(200, res)
                    return

                self._send_error_json(404, "接口不存在")
            except FileNotFoundError as exc:
                self._send_error_json(404, str(exc))
            except ValueError as exc:
                self._send_error_json(400, str(exc))
            except Exception as exc:
                logger.exception("Studio bridge request failed for %s", path)
                self._send_error_json(500, f"内部错误: {type(exc).__name__}: {exc}")

    return _Handler


class StudioBridgeServer:
    """Loopback-only zero-Qt HTTP bridge managing local config, sidecars, AI, and remote SW jobs."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        config_path: Optional[Path] = None,
        token: Optional[str] = None,
        agent_factory: Optional[AgentFactory] = None,
        sw_client_factory: Optional[SWClientFactory] = None,
        local_sw_engine_factory: Optional[LocalSWEngineFactory] = None,
    ) -> None:
        cleaned_host = str(host or "127.0.0.1").strip()
        if not is_loopback_host(cleaned_host):
            raise ValueError(f"安全限制：studio_bridge 仅允许绑定回环地址，拒绝 {cleaned_host!r}")
        if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
            raise ValueError(f"无效端口号: {port!r}")

        self.host = cleaned_host
        self.requested_port = port
        self.bound_port: int = 0
        self.config_path = Path(config_path) if config_path is not None else DEFAULT_STUDIO_CONFIG_PATH
        self.token: str = token if (token and isinstance(token, str)) else secrets.token_urlsafe(32)
        self._agent_factory: AgentFactory = agent_factory or _default_agent_factory
        self._sw_client_factory: SWClientFactory = sw_client_factory or _default_sw_client_factory
        self._local_sw_engine_factory: Optional[LocalSWEngineFactory] = local_sw_engine_factory

        self._lock = threading.Lock()
        self._local_sw_lock = threading.Lock()
        self._allowed_roots: Set[Path] = set()
        self._config: StudioConfig = load_studio_config(self.config_path)
        self._jobs: Dict[str, _StudioJob] = {}
        self._httpd: Optional[_StudioHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._running: bool = False

    def start_in_background(self) -> Tuple[str, int, str]:
        with self._lock:
            if self._running:
                return self.host, self.bound_port, self.token
        httpd = _StudioHTTPServer((self.host, self.requested_port), _make_handler_class(), self)
        bound_port = int(httpd.server_address[1])
        http_th = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="StudioBridge-HTTP",
            daemon=True,
        )
        with self._lock:
            self._httpd = httpd
            self.bound_port = bound_port
            self._http_thread = http_th
            self._running = True
        http_th.start()
        return self.host, bound_port, self.token

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._running = False
            httpd = self._httpd
            http_th = self._http_thread
            self._httpd = None
            self._http_thread = None
            jobs = list(self._jobs.values())
            for job in jobs:
                job.cancel_event.set()
                if job.status == "queued":
                    job.status = "cancelled"

        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception as exc:
                logger.debug("Studio bridge httpd shutdown error: %s", exc)
            try:
                httpd.server_close()
            except Exception as exc:
                logger.debug("Studio bridge httpd close error: %s", exc)

        if http_th is not None and http_th.is_alive():
            http_th.join(timeout=max(0.2, float(timeout)))
        for job in jobs:
            if job.thread is not None and job.thread.is_alive():
                job.thread.join(timeout=max(0.2, float(timeout) / max(1, len(jobs))))

    def _get_config(self) -> StudioConfig:
        with self._lock:
            return dataclasses.replace(self._config)

    def get_config_dict(self) -> Dict[str, Any]:
        return self._get_config().to_dict()

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            updated = self._config.apply_updates(updates)
            save_studio_config_atomic(self.config_path, updated)
            self._config = updated
            return updated.to_dict()

    def health_payload(self) -> Dict[str, Any]:
        cfg = self._get_config()
        with self._lock:
            active_jobs = sum(
                1 for j in self._jobs.values() if j.status in ("queued", "running")
            )
        return {
            "ok": True,
            "app_version": APP_VERSION,
            "python_version": sys.version.split()[0],
            "platform": sys.platform,
            "local_sw_supported": bool(
                sys.platform == "win32" or self._local_sw_engine_factory is not None
            ),
            "agy_cli_path": _detect_executable(cfg.agy_cli_path, ("agy",)),
            "codex_cli_path": _detect_executable(cfg.codex_cli_path, ("codex", "codex.cmd")),
            "active_jobs": active_jobs,
        }

    def _register_allowed_root(self, path: Path) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            return
        with self._lock:
            self._allowed_roots.add(resolved)

    def _resolve_allowed_media_file(self, raw_path: str) -> Tuple[Path, str, int]:
        if not isinstance(raw_path, str):
            raise _BridgeHttpError(400, "path 参数必须是字符串")
        cleaned = raw_path.strip()
        if not cleaned:
            raise _BridgeHttpError(400, "path 参数不能为空")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise _BridgeHttpError(400, "path 包含非法控制字符")
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            raise _BridgeHttpError(400, "path 必须是绝对路径")
        if candidate.is_symlink():
            raise _BridgeHttpError(403, "禁止访问符号链接文件")
        try:
            exists = candidate.exists()
        except OSError as exc:
            raise _BridgeHttpError(400, f"无效路径: {exc}") from exc
        if not exists:
            raise _BridgeHttpError(404, "文件不存在")
        if not candidate.is_file():
            raise _BridgeHttpError(403, "目标不是常规文件")

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise _BridgeHttpError(403, f"无法解析文件路径: {exc}") from exc

        with self._lock:
            allowed_roots = list(self._allowed_roots)
        matching_roots = [r for r in allowed_roots if resolved.is_relative_to(r)]
        if not matching_roots:
            raise _BridgeHttpError(403, "禁止访问工作区白名单之外的文件")

        safe_under_any_root = False
        for root in matching_roots:
            anc: Optional[Path] = None
            for parent in (candidate, *candidate.parents):
                try:
                    if parent.resolve() == root:
                        anc = parent
                        break
                except OSError:
                    continue
            if anc is None:
                continue
            if anc != candidate and anc.is_symlink():
                continue
            cur = candidate
            has_symlink = False
            while cur != anc:
                if cur.is_symlink():
                    has_symlink = True
                    break
                cur = cur.parent
            if not has_symlink:
                safe_under_any_root = True
                break
        if not safe_under_any_root:
            raise _BridgeHttpError(403, "禁止通过符号链接访问文件")

        ext = resolved.suffix.lower()
        content_type = _MEDIA_CONTENT_TYPES.get(ext)
        if ext not in _ALLOWED_MEDIA_EXTS or content_type is None:
            raise _BridgeHttpError(403, f"不支持的媒体文件扩展名: {ext or '(none)'}")

        try:
            st = resolved.stat()
        except OSError as exc:
            raise _BridgeHttpError(404, f"无法读取文件信息: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise _BridgeHttpError(403, "目标不是常规文件")
        if st.st_size > MAX_MEDIA_FILE_BYTES:
            raise _BridgeHttpError(
                413,
                f"文件超过大小上限 ({MAX_MEDIA_FILE_BYTES // (1024 * 1024)} MB)",
            )
        return resolved, content_type, int(st.st_size)

    def _run_with_local_sw_engine(
        self,
        app_cfg: AppConfig,
        fn: Callable[[Any], _T],
    ) -> _T:
        with self._local_sw_lock:
            pythoncom_mod: Any = None
            com_initialized = False
            try:
                import pythoncom as _pythoncom

                pythoncom_mod = _pythoncom
            except ImportError:
                pythoncom_mod = None
            if pythoncom_mod is not None:
                pythoncom_mod.CoInitialize()
                com_initialized = True
            engine: Any = None
            try:
                factory = self._local_sw_engine_factory or _default_local_sw_engine_factory
                engine = factory(app_cfg)
                return fn(engine)
            finally:
                if engine is not None:
                    try:
                        close_fn = getattr(engine, "close", None)
                        shutdown_fn = getattr(engine, "shutdown", None)
                        if callable(close_fn):
                            _call_accepting_kwargs(
                                close_fn,
                                close_owned_sw=bool(app_cfg.sw_close_on_exit),
                            )
                        elif callable(shutdown_fn):
                            _call_accepting_kwargs(
                                shutdown_fn,
                                close_owned_sw=bool(app_cfg.sw_close_on_exit),
                            )
                    except Exception as exc:
                        logger.warning("Local SW engine cleanup failed: %s", exc)
                if com_initialized and pythoncom_mod is not None:
                    try:
                        pythoncom_mod.CoUninitialize()
                    except Exception as exc:
                        logger.warning("pythoncom.CoUninitialize failed: %s", exc)

    def test_local_sw(self) -> Dict[str, Any]:
        if sys.platform != "win32" and self._local_sw_engine_factory is None:
            return {
                "ok": False,
                "supported": False,
                "version": "",
                "message": "本机 SolidWorks 仅支持 Windows，请使用远程 SW 建模机模式。",
            }
        cfg = dataclasses.replace(self._get_config(), sw_execution_mode="local")
        try:
            with tempfile.TemporaryDirectory(prefix="bp2sw_local_probe_") as tmp_dir:
                app_cfg = build_app_config(cfg, output_dir=Path(tmp_dir))

                def _probe(engine: Any) -> Dict[str, Any]:
                    ok, msg = engine.connect()
                    return {
                        "ok": bool(ok),
                        "supported": True,
                        "version": str(getattr(engine, "connected_version", "") or ""),
                        "message": str(msg),
                    }

                return self._run_with_local_sw_engine(app_cfg, _probe)
        except Exception as exc:
            logger.exception("Local SolidWorks connection test failed")
            return {
                "ok": False,
                "supported": True,
                "version": "",
                "message": f"本机 SolidWorks 连接异常: {exc}",
            }

    def _probe_remote(self, url: str, token: str, timeout_sec: int) -> Dict[str, Any]:
        cfg = self._get_config()
        probe_cfg = dataclasses.replace(
            cfg,
            sw_remote_url=url,
            sw_remote_token=token,
            sw_remote_timeout_sec=timeout_sec,
        )
        with tempfile.TemporaryDirectory(prefix="bp2sw_probe_") as tmp_dir:
            app_cfg = build_app_config(probe_cfg, output_dir=Path(tmp_dir))
            client = self._sw_client_factory(app_cfg)
            if hasattr(client, "_request_json"):
                t0 = time.perf_counter()
                try:
                    _status, data = client._request_json(
                        "GET", "/api/v1/health", timeout=8.0
                    )
                except ValueError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    return {
                        "ok": False,
                        "url": url,
                        "latency_ms": latency_ms,
                        "health": None,
                        "error": str(exc),
                    }
                except Exception as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    return {
                        "ok": False,
                        "url": url,
                        "latency_ms": latency_ms,
                        "health": None,
                        "error": f"远程 SW 建模机不可达: {exc}",
                    }
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if not data.get("ok"):
                    sw_msg = str(data.get("sw_message", "unknown"))
                    return {
                        "ok": False,
                        "url": url,
                        "latency_ms": latency_ms,
                        "health": None,
                        "error": f"远程 SW 建模机状态异常: {sw_msg}",
                    }
                return {
                    "ok": True,
                    "url": url,
                    "latency_ms": latency_ms,
                    "health": _normalize_remote_health(data),
                    "error": "",
                }
            if hasattr(client, "check_health_detailed"):
                ok, msg, telemetry = client.check_health_detailed(timeout=8.0)
                raw_tel = telemetry if isinstance(telemetry, dict) else {}
                latency_ms = float(raw_tel.get("latency_ms", 0.0) or 0.0)
                return {
                    "ok": bool(ok),
                    "url": url,
                    "latency_ms": latency_ms,
                    "health": _normalize_remote_health(raw_tel) if ok else None,
                    "error": "" if ok else str(msg),
                }
            ok, msg = client.check_health(timeout=8.0)
            return {
                "ok": bool(ok),
                "url": url,
                "latency_ms": 0.0,
                "health": (
                    _normalize_remote_health({"ok": True, "sw_message": str(msg)})
                    if ok
                    else None
                ),
                "error": "" if ok else str(msg),
            }

    def pair_remote(self, body: Dict[str, Any]) -> Dict[str, Any]:
        pairing = body.get("pairing")
        if not isinstance(pairing, str):
            raise ValueError("pairing 必须是字符串")
        clean_url, clean_token = parse_pairing_payload(pairing)
        timeout_sec = self._get_config().sw_remote_timeout_sec
        probe = self._probe_remote(clean_url, clean_token, timeout_sec)
        if probe["ok"]:
            with self._lock:
                updated = self._config.apply_updates(
                    {"sw_remote_url": clean_url, "sw_remote_token": clean_token}
                )
                save_studio_config_atomic(self.config_path, updated)
                self._config = updated
        return probe

    def test_remote(self, body: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_config()
        raw_url = body.get("url")
        raw_token = body.get("token")
        if raw_url is not None and not isinstance(raw_url, str):
            raise ValueError("url 必须是字符串")
        if raw_token is not None and not isinstance(raw_token, str):
            raise ValueError("token 必须是字符串")
        eff_url = (raw_url or "").strip() if raw_url is not None else ""
        if not eff_url:
            eff_url = cfg.sw_remote_url
        clean_url = validate_remote_url(eff_url, require_non_empty=True)
        eff_token = raw_token.strip() if raw_token is not None else cfg.sw_remote_token
        return self._probe_remote(clean_url, eff_token, cfg.sw_remote_timeout_sec)

    def _active_job_kind_for_source(
        self,
        source_resolved: str,
        *,
        exclude_job_id: Optional[str] = None,
    ) -> Optional[JobKind]:
        norm = os.path.normcase(source_resolved)
        with self._lock:
            for job in self._jobs.values():
                if exclude_job_id is not None and job.job_id == exclude_job_id:
                    continue
                if job.status in ("queued", "running") and os.path.normcase(job.source_path) == norm:
                    return job.kind
        return None

    def _build_task_dto(
        self,
        source_path: Path,
        sidecar_path: Optional[Path] = None,
        sidecar: Optional[SidecarDocument] = None,
        freshness: str = "none",
        *,
        exclude_job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        src = source_path.resolve()
        cfg = self._get_config()
        active_kind = self._active_job_kind_for_source(
            str(src), exclude_job_id=exclude_job_id
        )

        spec_dict: Optional[Dict[str, Any]] = None
        spec_obj: Optional[BlueprintSpec] = None
        if sidecar is not None and isinstance(sidecar.spec, dict):
            spec_dict = sidecar.spec
            try:
                spec_obj = BlueprintSpec.model_validate(spec_dict)
            except Exception:
                spec_obj = None

        sc_dir = sidecar_path.parent.resolve() if sidecar_path is not None else None
        artifacts = sidecar.modeling.artifacts if sidecar is not None else SidecarArtifacts()

        def _art(field_name: str) -> str:
            if sc_dir is None:
                return ""
            return _safe_resolve_under(sc_dir, getattr(artifacts, field_name, ""))

        preview_bp = _art("upright_image")
        if not preview_bp and src.suffix.lower() in RASTER_EXTS and src.is_file():
            preview_bp = str(src)

        is_non_part = bool(
            (sidecar is not None and sidecar.source.is_non_part) or is_non_part_spec(spec_obj)
        )
        qa_status = _normalize_qa_status(sidecar.qa.status if sidecar is not None else "")
        modeling_status = _normalize_modeling_status(
            sidecar.modeling.status if sidecar is not None else ""
        )

        if active_kind == "analyze":
            status = "识图中"
        elif active_kind == "build":
            status = "建模中"
        elif is_non_part:
            status = "非零件图"
        elif qa_status in ("质检通过", "质检未通过"):
            status = qa_status
        elif modeling_status:
            status = modeling_status
        elif spec_dict is not None:
            status = "已识图"
        else:
            status = "待识图"

        warnings: List[str] = list(spec_obj.warnings) if spec_obj is not None else []
        theoretical_mass = float(sidecar.modeling.theoretical_mass_kg) if sidecar else 0.0
        calculated_mass = float(sidecar.modeling.calculated_mass_kg) if sidecar else 0.0
        mass_diff_pct = sidecar.modeling.mass_diff_pct if sidecar else None

        output_layout = sidecar.output_layout if sidecar is not None else cfg.output_layout
        output_dir = str(sc_dir) if sc_dir is not None else ""
        sc_path_str = str(sidecar_path.resolve()) if sidecar_path is not None else ""
        source_kind = (
            sidecar.source.source_kind
            if (sidecar is not None and sidecar.source.source_kind)
            else _infer_source_kind(src)
        )

        return {
            "id": _task_id_for_source(src),
            "source_path": str(src),
            "filename": src.name,
            "drawing_number": (spec_obj.drawing_number if spec_obj else "") or str((spec_dict or {}).get("drawing_number") or ""),
            "part_name": (spec_obj.part_name if spec_obj else "") or str((spec_dict or {}).get("part_name") or ""),
            "material": (spec_obj.material if spec_obj else "") or str((spec_dict or {}).get("material") or ""),
            "source_kind": source_kind,
            "status": status,
            "freshness": freshness,
            "rotation_deg": int(sidecar.source.rotation_deg) if sidecar is not None else 0,
            "is_non_part": is_non_part,
            "output_layout": output_layout,
            "output_dir": output_dir,
            "sidecar_path": sc_path_str,
            "preview_blueprint_path": preview_bp,
            "preview_3d_path": _art("preview_3d"),
            "preview_3d_back_path": _art("preview_3d_back"),
            "preview_drw_path": _art("preview_drw"),
            "stl_preview_path": _art("stl_preview"),
            "pdf_path": _art("pdf"),
            "part_path": _art("part"),
            "step_path": _art("step"),
            "drawing_path": _art("drawing"),
            "dwg_path": _art("dwg"),
            "theoretical_mass_kg": theoretical_mass,
            "calculated_mass_kg": calculated_mass,
            "mass_diff_pct": mass_diff_pct,
            "warnings": warnings,
            "spec_json": json.dumps(spec_dict, ensure_ascii=False, indent=2) if spec_dict is not None else "",
            "custom_script": sidecar.modeling.custom_script if sidecar is not None else "",
            "qa_status": qa_status,
            "qa_score": sidecar.qa.score if sidecar is not None else None,
            "qa_3d_score": sidecar.qa.geometry_3d_score if sidecar is not None else None,
            "qa_2d_score": sidecar.qa.drawing_2d_score if sidecar is not None else None,
            "qa_summary": sidecar.qa.summary if sidecar is not None else "",
            "qa_issues": list(sidecar.qa.issues) if sidecar is not None else [],
            "notes": sidecar.notes if sidecar is not None else "",
            "updated_at": sidecar.updated_at if sidecar is not None else "",
        }

    def _load_or_init_sidecar(
        self,
        src: Path,
        *,
        preferred_layout: Optional[str] = None,
    ) -> Tuple[Path, SidecarDocument, Any]:
        """Return (sidecar_path, existing_or_new_doc, layout_target)."""
        cfg = self._get_config()
        existing_sc = find_sidecar_for_source(src)
        if existing_sc is not None:
            doc = read_sidecar(existing_sc)
            target = resolve_output_layout_paths(src, doc.output_layout)
            return existing_sc.resolve(), doc, target

        layout = preferred_layout or cfg.output_layout
        target = resolve_output_layout_paths(src, layout)
        rel_src = _to_posix_relpath(src, target.sidecar_path.parent)
        doc = SidecarDocument(
            schema_version=SIDECAR_SCHEMA_VERSION,
            output_layout=layout,
            updated_at=datetime.now(timezone.utc).isoformat(),
            source=SidecarSourceInfo(
                filename=src.name,
                rel_path_from_sidecar=rel_src,
                sha256=compute_file_sha256(src),
                rotation_deg=0,
                is_non_part=False,
                source_kind=_infer_source_kind(src),
            ),
        )
        return target.sidecar_path.resolve(), doc, target

    def _dto_for_source(self, src: Path) -> Dict[str, Any]:
        sc_path = find_sidecar_for_source(src)
        if sc_path is not None:
            doc = read_sidecar(sc_path)
            freshness = verify_sidecar_freshness(sc_path, doc)
            return self._build_task_dto(src, sc_path, doc, freshness)
        return self._build_task_dto(src, None, None, "none")

    def scan_workspace(self, body: Dict[str, Any]) -> Dict[str, Any]:
        raw_paths = body.get("paths")
        if not isinstance(raw_paths, list):
            raise ValueError("paths 必须是字符串数组")
        recursive = body.get("recursive", True)
        if not isinstance(recursive, bool):
            raise ValueError("recursive 必须是布尔值")

        seen: Set[str] = set()
        tasks: List[Dict[str, Any]] = []
        for item in raw_paths:
            if not isinstance(item, str):
                raise ValueError("paths 元素必须是字符串")
            cleaned = item.strip()
            if not cleaned or "\x00" in cleaned:
                continue
            target = Path(cleaned)
            if target.is_dir():
                target_resolved = target.resolve()
                self._register_allowed_root(target_resolved)
                for entry in scan_blueprints_with_sidecars(target, recursive=recursive):
                    src_resolved = entry.source_path.resolve()
                    if (
                        not entry.source_path.is_symlink()
                        and src_resolved.is_relative_to(target_resolved)
                    ):
                        self._register_allowed_root(src_resolved.parent)
                        if (
                            entry.sidecar_path is not None
                            and not entry.sidecar_path.is_symlink()
                        ):
                            sc_parent = entry.sidecar_path.parent.resolve()
                            if sc_parent.is_relative_to(target_resolved):
                                self._register_allowed_root(sc_parent)
                            if entry.sidecar is not None:
                                out_target = resolve_output_layout_paths(
                                    src_resolved, entry.sidecar.output_layout
                                )
                                out_dir_resolved = out_target.out_dir.resolve()
                                if (
                                    not out_target.out_dir.is_symlink()
                                    and out_dir_resolved.is_relative_to(target_resolved)
                                ):
                                    self._register_allowed_root(out_dir_resolved)
                    key = os.path.normcase(str(src_resolved))
                    if key in seen:
                        continue
                    seen.add(key)
                    tasks.append(
                        self._build_task_dto(
                            src_resolved,
                            entry.sidecar_path,
                            entry.sidecar,
                            entry.freshness or "none",
                        )
                    )
            elif target.is_file() and target.suffix.lower() in ALL_SUPPORTED_EXTS:
                src_resolved = target.resolve()
                if not target.is_symlink():
                    self._register_allowed_root(src_resolved.parent)
                    sc_path = find_sidecar_for_source(src_resolved)
                    if sc_path is not None and not sc_path.is_symlink():
                        sc_parent = sc_path.parent.resolve()
                        if sc_parent.is_relative_to(src_resolved.parent):
                            self._register_allowed_root(sc_parent)
                key = os.path.normcase(str(src_resolved))
                if key in seen:
                    continue
                seen.add(key)
                tasks.append(self._dto_for_source(src_resolved))

        return {"tasks": tasks}

    def rotate_task(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        delta_deg = body.get("delta_deg", 90)
        if isinstance(delta_deg, bool) or not isinstance(delta_deg, int):
            raise ValueError("delta_deg 必须是整数")
        if delta_deg % 90 != 0:
            raise ValueError("delta_deg 必须是 90 的整数倍")

        sc_path, doc, target = self._load_or_init_sidecar(src)
        self._register_allowed_root(src.parent)
        self._register_allowed_root(sc_path.parent)
        self._register_allowed_root(target.out_dir)
        old_rot = int(doc.source.rotation_deg)
        new_rot = (old_rot + delta_deg) % 360

        target.preview_dir.mkdir(parents=True, exist_ok=True)
        out_png = target.upright_image_path
        tmp_png = (
            out_png.parent
            / f".{out_png.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        try:
            if src.suffix.lower() in RASTER_EXTS:
                save_oriented_copy(str(src), str(tmp_png), rotation_cw_deg=new_rot)
            else:
                existing_up = _safe_resolve_under(sc_path.parent, doc.modeling.artifacts.upright_image)
                if existing_up:
                    save_oriented_copy(existing_up, str(tmp_png), rotation_cw_deg=delta_deg % 360)
                else:
                    with tempfile.TemporaryDirectory(prefix="bp2sw_rot_") as tmp_dir:
                        ing = ingest_source_file(str(src), tmp_dir)
                        if not ing.render_png_path or not os.path.isfile(ing.render_png_path):
                            raise ValueError(f"无法渲染图纸以执行旋转: {src.name}")
                        save_oriented_copy(ing.render_png_path, str(tmp_png), rotation_cw_deg=new_rot)
            os.replace(str(tmp_png), str(out_png))
        except Exception:
            try:
                if tmp_png.exists():
                    tmp_png.unlink()
            except OSError:
                pass
            raise

        rel_upright = _to_posix_relpath(out_png, sc_path.parent)
        updated_doc = doc.model_copy(
            update={
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "source": doc.source.model_copy(
                    update={
                        "rotation_deg": new_rot,
                        "sha256": compute_file_sha256(src),
                        "rel_path_from_sidecar": _to_posix_relpath(src, sc_path.parent),
                    }
                ),
                "modeling": doc.modeling.model_copy(
                    update={
                        "artifacts": doc.modeling.artifacts.model_copy(
                            update={"upright_image": rel_upright}
                        )
                    }
                ),
            }
        )
        write_sidecar_atomic(sc_path, updated_doc)
        freshness = verify_sidecar_freshness(sc_path, updated_doc)
        return {
            "ok": True,
            "task": self._build_task_dto(src, sc_path, updated_doc, freshness),
        }

    def update_task_spec(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        spec_json = body.get("spec_json")
        custom_script = body.get("custom_script")
        notes = body.get("notes")

        if spec_json is not None and not isinstance(spec_json, str):
            raise ValueError("spec_json 必须是字符串")
        if custom_script is not None and not isinstance(custom_script, str):
            raise ValueError("custom_script 必须是字符串")
        if notes is not None and not isinstance(notes, str):
            raise ValueError("notes 必须是字符串")

        parsed_spec: Optional[BlueprintSpec] = None
        if spec_json is not None:
            if not spec_json.strip():
                raise ValueError("spec_json 不能为空字符串")
            try:
                parsed_spec = BlueprintSpec.model_validate_json(spec_json)
            except Exception as exc:
                raise ValueError(f"spec_json 校验失败: {exc}") from exc

        sc_path, doc, target = self._load_or_init_sidecar(src)
        self._register_allowed_root(src.parent)
        self._register_allowed_root(sc_path.parent)
        self._register_allowed_root(target.out_dir)

        eff_spec = parsed_spec
        if eff_spec is None and isinstance(doc.spec, dict):
            try:
                eff_spec = BlueprintSpec.model_validate(doc.spec)
            except Exception:
                eff_spec = None

        theoretical_mass = float(doc.modeling.theoretical_mass_kg)
        warnings: List[str] = []
        if eff_spec is not None:
            val_res = validate_blueprint_spec(eff_spec)
            theoretical_mass = float(val_res.estimated_mass_kg or 0.0)
            warnings = list(val_res.warnings or [])

        mass_diff_pct = _compute_mass_diff_pct(doc.modeling.calculated_mass_kg, theoretical_mass)
        new_spec_dict = parsed_spec.model_dump(mode="json") if parsed_spec is not None else doc.spec
        new_is_non_part = is_non_part_spec(eff_spec) if eff_spec is not None else doc.source.is_non_part
        new_custom_script = custom_script if custom_script is not None else doc.modeling.custom_script
        new_notes = notes if notes is not None else doc.notes

        updated_doc = doc.model_copy(
            update={
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "source": doc.source.model_copy(
                    update={
                        "sha256": compute_file_sha256(src),
                        "rel_path_from_sidecar": _to_posix_relpath(src, sc_path.parent),
                        "is_non_part": new_is_non_part,
                    }
                ),
                "spec": new_spec_dict,
                "modeling": doc.modeling.model_copy(
                    update={
                        "theoretical_mass_kg": theoretical_mass,
                        "mass_diff_pct": mass_diff_pct,
                        "custom_script": new_custom_script,
                    }
                ),
                "notes": new_notes,
            }
        )
        write_sidecar_atomic(sc_path, updated_doc)
        freshness = verify_sidecar_freshness(sc_path, updated_doc)
        return {
            "ok": True,
            "task": self._build_task_dto(src, sc_path, updated_doc, freshness),
            "theoretical_mass_kg": theoretical_mass,
            "warnings": warnings,
        }

    def _register_and_start_job(
        self,
        kind: JobKind,
        source_path: Path,
        runner: Callable[[_StudioJob, Callable[[str], None]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex
        job = _StudioJob(job_id=job_id, kind=kind, source_path=str(source_path))

        def _append_log(msg: str) -> None:
            line = str(msg or "")
            if not line:
                return
            with self._lock:
                job.logs.append(line)

        def _worker() -> None:
            with self._lock:
                if job.cancel_event.is_set():
                    job.status = "cancelled"
                    job.error = "任务已取消"
                    return
                job.status = "running"
            try:
                task_dto = runner(job, _append_log)
            except Exception as exc:
                with self._lock:
                    if job.cancel_event.is_set():
                        job.status = "cancelled"
                        job.error = "任务已取消"
                    else:
                        job.status = "failed"
                        job.error = str(exc)
                    job.logs.append(f"[{job.status}] {job.error}")
            else:
                with self._lock:
                    if job.cancel_event.is_set():
                        job.status = "cancelled"
                        job.error = "任务已取消"
                    else:
                        job.status = "completed"
                        job.task = task_dto

        thread = threading.Thread(target=_worker, name=f"StudioJob-{kind}-{job_id[:8]}", daemon=True)
        job.thread = thread
        with self._lock:
            self._prune_jobs_locked()
            self._jobs[job_id] = job
        thread.start()
        return {"job_id": job_id}

    def _prune_jobs_locked(self) -> None:
        if len(self._jobs) < _MAX_JOB_RECORDS:
            return
        terminal_ids = [
            jid for jid, j in self._jobs.items() if j.status in _TERMINAL_JOB_STATUSES
        ]
        for jid in terminal_ids[: len(self._jobs) - _MAX_JOB_RECORDS + 1]:
            self._jobs.pop(jid, None)

    def get_job_snapshot(self, job_id: str, *, log_offset: int = 0) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            total = len(job.logs)
            safe_off = max(0, min(log_offset, total))
            return {
                "job_id": job.job_id,
                "kind": job.kind,
                "source_path": job.source_path,
                "status": job.status,
                "logs": list(job.logs[safe_off:]),
                "next_log_offset": total,
                "error": job.error,
                "task": dict(job.task) if job.task is not None else None,
            }

    def cancel_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status not in _TERMINAL_JOB_STATUSES:
                job.cancel_event.set()
                if job.status == "queued":
                    job.status = "cancelled"
                    job.error = "任务已取消"
                return {"job_id": job.job_id, "status": "cancelled"}
            return {"job_id": job.job_id, "status": job.status}

    def _ingest_for_analysis(
        self,
        src: Path,
        tmp_dir: Path,
        cfg: StudioConfig,
        log_cb: Callable[[str], None],
    ) -> Any:
        if src.suffix.lower() == ".dwg":
            if cfg.sw_execution_mode == "local":
                return ingest_source_file(str(src), str(tmp_dir))
            if cfg.sw_remote_url:
                try:
                    log_cb("尝试通过远程 SW 建模机转码 DWG...")
                    app_cfg = build_app_config(cfg, output_dir=tmp_dir)
                    client = self._sw_client_factory(app_cfg)
                    cache_dir = tmp_dir / "_remote_dwg"
                    ing = client.ingest_dwg(src, cache_dir)
                    if ing.render_png_path and os.path.isfile(ing.render_png_path):
                        return ing
                    log_cb("远程 DWG 转码未返回预览图，回退至本地解析")
                except Exception as exc:
                    log_cb(f"远程 DWG 转码不可用，回退至本地解析: {exc}")
        return ingest_source_file(str(src), str(tmp_dir))

    def _run_qa_internal(
        self,
        src: Path,
        sc_path: Path,
        doc: SidecarDocument,
        target: Any,
        cfg: StudioConfig,
        tmp_dir: Path,
        cancel_event: threading.Event,
        log_cb: Callable[[str], None],
    ) -> SidecarDocument:
        sc_dir = sc_path.parent
        prev_drw = _safe_resolve_under(sc_dir, doc.modeling.artifacts.preview_drw)
        prev_3d = _safe_resolve_under(sc_dir, doc.modeling.artifacts.preview_3d)
        prev_3d_back = _safe_resolve_under(sc_dir, doc.modeling.artifacts.preview_3d_back)
        if not prev_drw and not prev_3d:
            raise ValueError("缺少可对比的 2D/3D 预览图，请先完成建模")

        orig_img = _safe_resolve_under(sc_dir, doc.modeling.artifacts.upright_image)
        orig_rot = 0
        if not orig_img:
            if src.suffix.lower() in RASTER_EXTS:
                orig_img = str(src)
                orig_rot = int(doc.source.rotation_deg)
            else:
                ing = ingest_source_file(str(src), str(tmp_dir))
                orig_img = ing.render_png_path
                orig_rot = int(doc.source.rotation_deg)
        if not orig_img or not os.path.isfile(orig_img):
            raise ValueError("无法获取原始蓝图预览图用于质检")

        spec_obj: Optional[BlueprintSpec] = None
        if isinstance(doc.spec, dict):
            try:
                spec_obj = BlueprintSpec.model_validate(doc.spec)
            except Exception:
                spec_obj = None

        app_cfg = build_app_config(cfg, output_dir=tmp_dir)
        agent = self._agent_factory(app_cfg)
        log_cb(f"正在调用 {cfg.ai_engine} 执行视觉质检...")
        report_raw = _call_accepting_kwargs(
            agent.qa_compare_drawing,
            orig_img,
            orig_rot,
            prev_drw or "",
            spec=spec_obj,
            progress_cb=log_cb,
            cancel_event=cancel_event,
            generated_3d_png_path=prev_3d,
            generated_3d_back_png_path=prev_3d_back,
        )
        report = (
            report_raw
            if isinstance(report_raw, QAReport)
            else QAReport.model_validate(report_raw)
        )
        qa_info = SidecarQAInfo(
            status="passed" if report.passed else "failed",
            score=report.score,
            geometry_3d_score=report.geometry_3d_score,
            drawing_2d_score=report.drawing_2d_score,
            orig_dim_count=report.orig_dim_count,
            gen_dim_count=report.gen_dim_count,
            summary=report.summary,
            issues=[issue.model_dump(mode="json") for issue in report.issues],
        )
        updated_doc = doc.model_copy(
            update={
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "qa": qa_info,
            }
        )
        write_sidecar_atomic(sc_path, updated_doc)
        log_cb(f"质检完成: {'通过' if report.passed else '未通过'} ({report.score}/100)")
        return updated_doc

    def submit_analyze_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        repair_feedback = body.get("repair_feedback", "")
        if not isinstance(repair_feedback, str):
            raise ValueError("repair_feedback 必须是字符串")
        self._register_allowed_root(src.parent)

        def _runner(job: _StudioJob, log_cb: Callable[[str], None]) -> Dict[str, Any]:
            cfg = self._get_config()
            sc_path, doc, target = self._load_or_init_sidecar(src)
            self._register_allowed_root(sc_path.parent)
            self._register_allowed_root(target.out_dir)
            with tempfile.TemporaryDirectory(prefix="bp2sw_analyze_") as tmp_str:
                tmp_dir = Path(tmp_str)
                if job.cancel_event.is_set():
                    raise RuntimeError("任务已取消")

                log_cb(f"正在预处理图纸: {src.name}")
                ing = self._ingest_for_analysis(src, tmp_dir, cfg, log_cb)
                if not ing.render_png_path or not os.path.isfile(ing.render_png_path):
                    raise RuntimeError(f"无法生成图纸预览 PNG: {src.name}")

                if job.cancel_event.is_set():
                    raise RuntimeError("任务已取消")

                prev_spec: Optional[BlueprintSpec] = None
                if isinstance(doc.spec, dict):
                    try:
                        prev_spec = BlueprintSpec.model_validate(doc.spec)
                    except Exception:
                        prev_spec = None

                bom_hint: Dict[str, Any] = {}
                if ing.vector_summary:
                    bom_hint["vector_summary"] = ing.vector_summary
                if ing.title_block_attrs:
                    bom_hint["title_block_attrs"] = dict(ing.title_block_attrs)
                if getattr(ing, "part_crop_png_path", ""):
                    bom_hint["part_crop_path"] = ing.part_crop_png_path

                app_cfg = build_app_config(cfg, output_dir=tmp_dir)
                agent = self._agent_factory(app_cfg)
                log_cb(f"正在调用 {cfg.ai_engine} 识图...")
                spec_raw, applied_rot = _call_accepting_kwargs(
                    agent.analyze_blueprint,
                    ing.render_png_path,
                    current_rotation_deg=int(doc.source.rotation_deg),
                    bom_hint=bom_hint or None,
                    progress_cb=log_cb,
                    cancel_event=job.cancel_event,
                    repair_feedback=repair_feedback,
                    previous_spec=prev_spec,
                )
                if job.cancel_event.is_set():
                    raise RuntimeError("任务已取消")

                spec = (
                    spec_raw
                    if isinstance(spec_raw, BlueprintSpec)
                    else BlueprintSpec.model_validate(spec_raw)
                )
                norm_rot = int(applied_rot) % 360
                if norm_rot not in (0, 90, 180, 270):
                    norm_rot = int(doc.source.rotation_deg)

                art_updates: Dict[str, str] = {}
                if norm_rot != 0 or src.suffix.lower() not in RASTER_EXTS:
                    target.preview_dir.mkdir(parents=True, exist_ok=True)
                    tmp_up = (
                        target.preview_dir
                        / f".upright_{os.getpid()}_{uuid.uuid4().hex[:6]}.png"
                    )
                    try:
                        save_oriented_copy(
                            ing.render_png_path,
                            str(tmp_up),
                            rotation_cw_deg=norm_rot,
                        )
                        os.replace(str(tmp_up), str(target.upright_image_path))
                    except Exception:
                        if tmp_up.exists():
                            try:
                                tmp_up.unlink()
                            except OSError:
                                pass
                        raise
                    art_updates["upright_image"] = _to_posix_relpath(
                        target.upright_image_path, sc_path.parent
                    )

                if ing.dxf_path and os.path.isfile(ing.dxf_path):
                    _move_file_atomic(
                        Path(ing.dxf_path),
                        target.dxf_path,
                        forbidden_target=src,
                    )
                    art_updates["dxf"] = _to_posix_relpath(target.dxf_path, sc_path.parent)

                val_res = validate_blueprint_spec(spec)
                theo_mass = float(val_res.estimated_mass_kg or 0.0)
                mass_diff = _compute_mass_diff_pct(doc.modeling.calculated_mass_kg, theo_mass)
                merged_warnings = list(spec.warnings)
                for w in val_res.warnings:
                    if w not in merged_warnings:
                        merged_warnings.append(w)
                if merged_warnings != list(spec.warnings):
                    spec = spec.model_copy(update={"warnings": merged_warnings})

                updated_doc = doc.model_copy(
                    update={
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "source": doc.source.model_copy(
                            update={
                                "filename": src.name,
                                "rel_path_from_sidecar": _to_posix_relpath(src, sc_path.parent),
                                "sha256": compute_file_sha256(src),
                                "rotation_deg": norm_rot,
                                "is_non_part": is_non_part_spec(spec),
                                "source_kind": ing.source_kind or _infer_source_kind(src),
                                "vector_summary": ing.vector_summary or doc.source.vector_summary,
                                "title_block_attrs": dict(ing.title_block_attrs or doc.source.title_block_attrs),
                            }
                        ),
                        "spec": spec.model_dump(mode="json"),
                        "modeling": doc.modeling.model_copy(
                            update={
                                "theoretical_mass_kg": theo_mass,
                                "mass_diff_pct": mass_diff,
                                "artifacts": (
                                    doc.modeling.artifacts.model_copy(update=art_updates)
                                    if art_updates
                                    else doc.modeling.artifacts
                                ),
                            }
                        ),
                    }
                )
                write_sidecar_atomic(sc_path, updated_doc)
                log_cb(f"识图完成: {spec.drawing_number} {spec.part_name}".strip())
                freshness = verify_sidecar_freshness(sc_path, updated_doc)
                return self._build_task_dto(
                    src, sc_path, updated_doc, freshness, exclude_job_id=job.job_id
                )

        return self._register_and_start_job("analyze", src, _runner)

    def submit_build_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        repair_mode = body.get("repair_mode", "rebuild_3d")
        if not isinstance(repair_mode, str) or repair_mode not in VALID_REPAIR_MODES:
            raise ValueError(f"不支持的 repair_mode: {repair_mode!r}（可选: {VALID_REPAIR_MODES}）")
        self._register_allowed_root(src.parent)

        def _runner(job: _StudioJob, log_cb: Callable[[str], None]) -> Dict[str, Any]:
            cfg = self._get_config()
            sc_path = find_sidecar_for_source(src)
            if sc_path is None:
                raise ValueError("尚未生成识图结果 (.bp2sw.json)，请先执行识图")
            doc = read_sidecar(sc_path)
            if not isinstance(doc.spec, dict):
                raise ValueError("sidecar 缺少 BlueprintSpec，请先执行识图")
            spec = BlueprintSpec.model_validate(doc.spec)
            if is_non_part_spec(spec):
                raise ValueError("非零件图无需执行 SolidWorks 建模")
            if cfg.sw_execution_mode == "local":
                if sys.platform != "win32" and self._local_sw_engine_factory is None:
                    raise ValueError(
                        "当前非 Windows 系统，无法使用本机 SolidWorks 模式，请切换为远程 SW 建模机模式"
                    )
            else:
                if not cfg.sw_remote_url:
                    raise ValueError("尚未配置远程 SolidWorks 建模机地址，请先配对或设置 sw_remote_url")

            target = resolve_output_layout_paths(src, doc.output_layout)
            sc_dir = sc_path.parent
            self._register_allowed_root(sc_dir)
            self._register_allowed_root(target.out_dir)
            source_dxf_path = _safe_resolve_under(sc_dir, doc.modeling.artifacts.dxf)
            existing_part_path = (
                _safe_resolve_under(sc_dir, doc.modeling.artifacts.part)
                if repair_mode == "reannotate_2d"
                else ""
            )

            with tempfile.TemporaryDirectory(prefix="bp2sw_build_") as tmp_str:
                staging_dir = Path(tmp_str)
                app_cfg = build_app_config(
                    cfg,
                    output_dir=staging_dir,
                    export_stl_preview=True,
                )
                if cfg.sw_execution_mode == "local":
                    def _run_local(engine: Any) -> Any:
                        ok, conn_msg = engine.connect()
                        if not ok:
                            raise RuntimeError(f"本机 SolidWorks 连接失败: {conn_msg}")
                        if (
                            repair_mode == "reannotate_2d"
                            and existing_part_path
                            and os.path.isfile(existing_part_path)
                        ):
                            drws_dir = staging_dir / "drawings"
                            prev_dir = staging_dir / "_previews"
                            drws_dir.mkdir(parents=True, exist_ok=True)
                            prev_dir.mkdir(parents=True, exist_ok=True)
                            base_name = (
                                target.drawing_path.stem
                                or Path(existing_part_path).stem
                                or "drawing"
                            )
                            out_drw = (
                                str(drws_dir / f"{base_name}.SLDDRW")
                                if cfg.export_slddrw
                                else ""
                            )
                            out_pdf = (
                                str(drws_dir / f"{base_name}.pdf")
                                if cfg.export_pdf
                                else ""
                            )
                            out_dwg = (
                                str(drws_dir / f"{base_name}.dwg")
                                if cfg.export_dwg
                                else ""
                            )
                            need_drw = bool(
                                cfg.export_slddrw or cfg.export_pdf or cfg.export_dwg
                            )
                            prev_drw = (
                                str(prev_dir / f"{base_name}_drw.png")
                                if need_drw
                                else ""
                            )
                            log_cb(
                                f"正在本机 SolidWorks 仅重出 2D 工程图: {Path(existing_part_path).name}"
                            )
                            return engine.rebuild_drawing_only(
                                existing_part_path,
                                spec,
                                out_drw,
                                out_pdf,
                                out_dwg,
                                prev_drw,
                                log_cb,
                            )
                        log_cb(f"正在本机 SolidWorks 执行建模 ({repair_mode}): {src.name}")
                        return engine.build_part_and_drawing(
                            spec,
                            custom_script=doc.modeling.custom_script,
                            source_dxf_path=source_dxf_path,
                            log_cb=log_cb,
                        )

                    out = self._run_with_local_sw_engine(app_cfg, _run_local)
                else:
                    client = self._sw_client_factory(app_cfg)
                    log_cb(f"正在派发远程 SW 建模 ({repair_mode}): {src.name}")
                    out = client.build_part_and_drawing(
                        app_cfg,
                        spec,
                        custom_script=doc.modeling.custom_script,
                        source_dxf_path=source_dxf_path,
                        log_cb=log_cb,
                        repair_mode=repair_mode,
                        existing_part_path=existing_part_path,
                        cancel_event=job.cancel_event,
                    )
                if job.cancel_event.is_set():
                    raise RuntimeError("任务已取消")

                # Move deliverables from staging dir into collision-safe layout destinations.
                art_updates: Dict[str, str] = {}
                role_targets: List[Tuple[str, str, Path, bool]] = [
                    ("part", out.part_path, target.part_path, bool(cfg.export_sldprt)),
                    ("step", out.step_path, target.step_path, bool(cfg.export_step)),
                    ("drawing", out.drawing_path, target.drawing_path, bool(cfg.export_slddrw)),
                    ("pdf", out.pdf_path, target.pdf_path, bool(cfg.export_pdf)),
                    ("dwg", out.dwg_path, target.dwg_path, bool(cfg.export_dwg)),
                    ("stl_preview", getattr(out, "stl_preview_path", ""), target.stl_preview_path, True),
                    ("preview_3d", out.preview_3d_path, target.preview_3d_path, True),
                    ("preview_3d_back", out.preview_3d_back_path, target.preview_3d_back_path, True),
                    ("preview_drw", out.preview_drw_path, target.preview_drw_path, True),
                ]
                for role, raw_src_p, dst_p, should_save in role_targets:
                    if not should_save or not raw_src_p:
                        continue
                    cand_src = Path(raw_src_p)
                    if not cand_src.is_file():
                        continue
                    # For reannotate_2d, existing_part_path may already reside at target.part_path.
                    if os.path.normcase(str(cand_src.resolve())) != os.path.normcase(str(dst_p.resolve())):
                        _move_file_atomic(cand_src, dst_p, forbidden_target=src)
                    art_updates[role] = _to_posix_relpath(dst_p, sc_dir)

                val_res = validate_blueprint_spec(spec)
                theo_mass = float(val_res.estimated_mass_kg or doc.modeling.theoretical_mass_kg or 0.0)
                calc_mass = float(out.calculated_mass_kg or 0.0)
                mass_diff = _compute_mass_diff_pct(calc_mass, theo_mass)

                updated_doc = doc.model_copy(
                    update={
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "modeling": SidecarModelingInfo(
                            status="completed",
                            calculated_mass_kg=calc_mass,
                            theoretical_mass_kg=theo_mass,
                            mass_diff_pct=mass_diff,
                            custom_script=doc.modeling.custom_script,
                            features=list(out.features or []),
                            failed_boss_count=int(getattr(out, "failed_boss_count", 0) or 0),
                            failed_cut_count=int(out.failed_cut_count or 0),
                            failed_feature_details=list(getattr(out, "failed_feature_details", None) or []),
                            unconsumed_sketch_count=int(out.unconsumed_sketch_count or 0),
                            drawing_only=bool(out.drawing_only),
                            artifacts=doc.modeling.artifacts.model_copy(update=art_updates),
                        ),
                    }
                )
                write_sidecar_atomic(sc_path, updated_doc)
                log_cb(f"建模完成，结果已写入: {target.out_dir}")

                if cfg.auto_qa_after_sw and (
                    art_updates.get("preview_drw") or art_updates.get("preview_3d")
                ):
                    try:
                        updated_doc = self._run_qa_internal(
                            src,
                            sc_path,
                            updated_doc,
                            target,
                            cfg,
                            staging_dir,
                            job.cancel_event,
                            log_cb,
                        )
                    except Exception as exc:
                        log_cb(f"自动质检失败（建模产物已保留）: {exc}")

                freshness = verify_sidecar_freshness(sc_path, updated_doc)
                return self._build_task_dto(
                    src, sc_path, updated_doc, freshness, exclude_job_id=job.job_id
                )

        return self._register_and_start_job("build", src, _runner)

    def submit_qa_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        self._register_allowed_root(src.parent)

        def _runner(job: _StudioJob, log_cb: Callable[[str], None]) -> Dict[str, Any]:
            cfg = self._get_config()
            sc_path = find_sidecar_for_source(src)
            if sc_path is None:
                raise ValueError("尚未生成 sidecar 文件，请先完成识图与建模")
            doc = read_sidecar(sc_path)
            target = resolve_output_layout_paths(src, doc.output_layout)
            self._register_allowed_root(sc_path.parent)
            self._register_allowed_root(target.out_dir)
            with tempfile.TemporaryDirectory(prefix="bp2sw_qa_") as tmp_str:
                updated_doc = self._run_qa_internal(
                    src,
                    sc_path,
                    doc,
                    target,
                    cfg,
                    Path(tmp_str),
                    job.cancel_event,
                    log_cb,
                )
                freshness = verify_sidecar_freshness(sc_path, updated_doc)
                return self._build_task_dto(
                    src, sc_path, updated_doc, freshness, exclude_job_id=job.job_id
                )

        return self._register_and_start_job("qa", src, _runner)


def _start_stdin_eof_watcher(shutdown_event: threading.Event) -> None:
    def _watch() -> None:
        try:
            buf = sys.stdin.buffer
            while True:
                chunk = buf.read(1)
                if not chunk:
                    break
        except (OSError, ValueError):
            pass
        finally:
            shutdown_event.set()

    th = threading.Thread(target=_watch, name="StudioBridge-StdinWatch", daemon=True)
    th.start()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bp2sw.studio_bridge",
        description="启动零 Qt 本机无头 Studio HTTP Bridge 服务",
    )
    parser.add_argument("--host", default="127.0.0.1", help="仅允许回环地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=0, help="监听端口（默认 0 自动分配）")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_STUDIO_CONFIG_PATH),
        help="独立 Studio 配置文件路径（默认 ~/.bp2sw_studio_config.json）",
    )
    parser.add_argument(
        "--exit-on-stdin-eof",
        action="store_true",
        help="当父进程关闭 stdin 时自动优雅退出",
    )
    args = parser.parse_args(argv)

    if not is_loopback_host(args.host):
        sys.stderr.write(
            f"ERROR: studio_bridge only allows loopback hosts (got {args.host!r}).\n"
        )
        sys.stderr.flush()
        return 2

    server = StudioBridgeServer(
        host=args.host,
        port=args.port,
        config_path=Path(args.config).expanduser(),
    )
    _host, bound_port, token = server.start_in_background()

    ready_payload = json.dumps(
        {"port": bound_port, "token": token, "pid": os.getpid()},
        ensure_ascii=False,
    )
    sys.stdout.write(f"READY {ready_payload}\n")
    sys.stdout.flush()

    shutdown_event = threading.Event()
    if args.exit_on_stdin_eof:
        _start_stdin_eof_watcher(shutdown_event)

    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(timeout=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
