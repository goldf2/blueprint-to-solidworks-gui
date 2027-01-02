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
import socket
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
from bp2sw.sidecar_store import (
    CompanionLayout,
    SIDECAR_SCHEMA_VERSION,
    compute_file_sha256,
    ensure_companion_dirs,
    load_sidecar_json,
    resolve_companion_layout,
    save_sidecar_dict_atomic,
    scan_blueprints_with_sidecars,
    verify_sidecar_freshness,
)
from bp2sw.sw_remote import (
    JOB_ID_RE,
    RemoteSWClient,
    is_loopback_host,
    parse_pairing_payload,
    validate_remote_url,
)
from bp2sw.studio_updater import (
    StudioUpdateInfo,
    VALID_UPDATE_SOURCES,
    check_studio_updates,
    download_and_verify_update,
    prepare_and_launch_macos_app_update,
    prepare_and_launch_windows_installer_update,
)
from bp2sw.version import APP_VERSION
from sw_server.relay_worker import (
    CloudRelayClient,
    DEFAULT_RELAY_URL,
    OutboundRelayWorker,
    RelayHTTPError,
    _execute_local_ingest_dwg,
    execute_build_with_engine,
    validate_node_id,
)

logger = logging.getLogger(__name__)

DEFAULT_STUDIO_CONFIG_PATH: Path = Path.home() / ".bp2sw_studio_config.json"
MAX_REQUEST_BYTES: int = 16 * 1024 * 1024  # 16 MB
MAX_MEDIA_FILE_BYTES: int = 100 * 1024 * 1024  # 100 MB
VALID_SW_EXECUTION_MODES: Tuple[str, ...] = ("local", "cloud", "remote")
_CLOUD_NODE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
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
OUTPUT_LAYOUTS: Tuple[str, ...] = ("sidecar", "centralized")
_LEGACY_LAYOUT_ALIASES: Dict[str, str] = {"per_file_folder": "sidecar"}
_DELIVERABLE_ART_KEYS = frozenset({"sldprt", "step", "slddrw", "pdf", "dwg"})
_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
_SECRET_CONFIG_FIELDS = frozenset(
    {"sw_remote_token", "cloud_access_token", "gemini_api_key", "openai_api_key"}
)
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


_SIDECAR_ARTIFACT_KEYS: Tuple[str, ...] = (
    "sldprt",
    "step",
    "slddrw",
    "pdf",
    "dwg",
    "preview_3d",
    "preview_3d_back",
    "preview_drw",
    "preview_stl",
    "preview_upright",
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
    "cloud_share_local_sw",
    "auto_check_updates",
    "include_prereleases",
)

_STR_CONFIG_FIELDS: Tuple[str, ...] = (
    "sw_execution_mode",
    "sw_remote_url",
    "sw_remote_token",
    "cloud_relay_url",
    "cloud_access_token",
    "cloud_user_id",
    "cloud_user_name",
    "cloud_user_email",
    "cloud_node_id",
    "cloud_local_node_id",
    "output_layout",
    "ai_engine",
    "model",
    "gemini_api_key",
    "openai_api_key",
    "openai_base_url",
    "agy_cli_path",
    "codex_cli_path",
    "update_source",
    "ignored_update_version",
)


def _safe_share_node_id(existing: str) -> str:
    cleaned = str(existing or "").strip()
    if _CLOUD_NODE_ID_RE.fullmatch(cleaned):
        return cleaned
    return f"win-{uuid.uuid4().hex[:12]}"


def _sanitize_secret(text: str, secret: str) -> str:
    cleaned = str(text or "")
    if secret and len(secret) >= 6:
        cleaned = cleaned.replace(secret, "***")
    return cleaned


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
        raw.startswith(("/", "\\"))
        or PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or bool(PureWindowsPath(raw).drive)
    ):
        return ""
    parts = [p for p in raw.replace("\\", "/").split("/") if p and p != "."]
    if not parts or ".." in parts:
        return ""
    try:
        base_resolved = base_dir.resolve()
        cur = base_resolved
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return ""
        cand = cur.resolve()
    except OSError:
        return ""
    if not cand.is_relative_to(base_resolved):
        return ""
    return str(cand) if cand.is_file() else ""


def _stat_source_meta(src: Path) -> Tuple[int, int]:
    try:
        st = src.stat()
        return int(st.st_size), int(st.st_mtime_ns)
    except OSError:
        return 0, 0


def _opt_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _opt_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    return None


def _normalize_output_layout(raw: str, fallback: str = "sidecar") -> str:
    val = str(raw or "").strip()
    if not val:
        return fallback
    val = _LEGACY_LAYOUT_ALIASES.get(val, val)
    return val if val in OUTPUT_LAYOUTS else fallback


def _default_centralized_output_dir() -> Path:
    return Path(AppConfig().output_dir)


def _new_sidecar_payload(src: Path) -> Dict[str, Any]:
    file_size, mtime_ns = _stat_source_meta(src)
    return {
        "schema_version": SIDECAR_SCHEMA_VERSION,
        "source_filename": src.name,
        "source_sha256": compute_file_sha256(src),
        "file_size": file_size,
        "mtime_ns": mtime_ns,
        "rotation_deg": 0,
        "drawing_number": "",
        "part_name": "",
        "material": "",
        "bom_qty": "",
        "bom_weight_kg": None,
        "analyze_status": "",
        "sw_status": "",
        "qa_status": "",
        "spec": None,
        "custom_script": "",
        "calculated_mass_kg": None,
        "theoretical_mass_kg": 0.0,
        "mass_diff_pct": None,
        "qa": {
            "status": "",
            "score": None,
            "score_3d": None,
            "score_2d": None,
            "orig_dim_count": None,
            "gen_dim_count": None,
            "repair_round": 0,
            "reannotate_round": 0,
            "summary": "",
            "issues": [],
            "last_issues": "",
        },
        "artifacts": {k: "" for k in _SIDECAR_ARTIFACT_KEYS},
        "notes": "",
        "source_kind": _infer_source_kind(src),
        "vector_summary": "",
        "title_block_attrs": {},
        "manual_non_part": False,
        "failed_boss_count": 0,
        "failed_cut_count": 0,
        "failed_feature_details": [],
        "unconsumed_sketch_count": 0,
        "drawing_only": False,
        "output_layout": "sidecar",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _ensure_sidecar_saved(layout: CompanionLayout, payload: Dict[str, Any]) -> None:
    ok, err = save_sidecar_dict_atomic(layout, payload)
    if not ok:
        raise RuntimeError(f"无法写入 sidecar 文件: {err}")


def _resolve_deliverable_from_payload(
    payload: Dict[str, Any],
    layout: CompanionLayout,
    art_key: str,
) -> str:
    artifacts = payload.get("artifacts")
    if isinstance(artifacts, dict):
        rel = artifacts.get(art_key)
        if isinstance(rel, str) and rel.strip():
            resolved = _safe_resolve_under(layout.companion_dir, rel)
            if resolved:
                return resolved
    if art_key in _DELIVERABLE_ART_KEYS:
        cent_artifacts = payload.get("centralized_artifacts")
        if isinstance(cent_artifacts, dict):
            cent_rel = cent_artifacts.get(art_key)
            if isinstance(cent_rel, str) and cent_rel.strip():
                return _safe_resolve_under(_default_centralized_output_dir(), cent_rel)
    return ""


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
        with open(src, "rb") as src_fh, open(tmp_path, "wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        try:
            shutil.copystat(str(src), str(tmp_path))
        except OSError:
            pass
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
    cloud_relay_url: str = DEFAULT_RELAY_URL
    cloud_access_token: str = ""
    cloud_user_id: str = ""
    cloud_user_name: str = ""
    cloud_user_email: str = ""
    cloud_node_id: str = ""
    cloud_share_local_sw: bool = False
    cloud_local_node_id: str = ""
    output_layout: str = "sidecar"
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
    update_source: str = "auto"
    auto_check_updates: bool = True
    include_prereleases: bool = False
    ignored_update_version: str = ""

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

        data["output_layout"] = _LEGACY_LAYOUT_ALIASES.get(
            data["output_layout"], data["output_layout"]
        )
        if data["output_layout"] not in OUTPUT_LAYOUTS:
            raise ValueError(
                f"不支持的 output_layout: {data['output_layout']!r}（可选: {OUTPUT_LAYOUTS}）"
            )

        data["sw_remote_url"] = validate_remote_url(
            data["sw_remote_url"], require_non_empty=False
        )

        data["cloud_relay_url"] = validate_remote_url(
            data["cloud_relay_url"], require_non_empty=False
        )

        for node_field in ("cloud_node_id", "cloud_local_node_id"):
            raw_nid = data[node_field]
            if raw_nid and not _CLOUD_NODE_ID_RE.fullmatch(raw_nid):
                raise ValueError(
                    f"无效的 {node_field}: 需为 4-64 位字母、数字、点、下划线或连字符"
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

        if data["update_source"] not in VALID_UPDATE_SOURCES:
            raise ValueError(
                f"不支持的 update_source: {data['update_source']!r}（可选: {VALID_UPDATE_SOURCES}）"
            )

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
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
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

            if path == "/local/cloud/status":
                self._send_json(200, self._owner.cloud_status())
                return

            if path == "/local/cloud/nodes":
                self._send_json(200, self._owner.cloud_list_nodes())
                return

            if path == "/local/updates/status":
                self._send_json(200, self._owner.get_update_status())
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
                    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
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

                if path == "/local/cloud/login/start":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.cloud_login_start(body))
                    return

                if path == "/local/cloud/login/poll":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.cloud_login_poll(body))
                    return

                if path == "/local/cloud/logout":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.cloud_logout())
                    return

                if path == "/local/cloud/nodes/select":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.cloud_select_node(body))
                    return

                if path == "/local/cloud/share":
                    body = self._read_json_body()
                    if body is None:
                        return
                    self._send_json(200, self._owner.cloud_set_share(body))
                    return

                if path == "/local/updates/check":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.check_updates(body))
                    return

                if path == "/local/updates/download":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(202, self._owner.start_update_download(body))
                    return

                if path == "/local/updates/cancel":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.cancel_update_download())
                    return

                if path == "/local/updates/apply":
                    body = self._read_json_body(optional=True)
                    if body is None:
                        return
                    self._send_json(200, self._owner.apply_staged_update(body))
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
            except _BridgeHttpError as exc:
                self._send_error_json(exc.status_code, exc.message)
            except FileNotFoundError as exc:
                self._send_error_json(404, str(exc))
            except ValueError as exc:
                self._send_error_json(400, str(exc))
            except RelayHTTPError as exc:
                status = exc.status_code if 400 <= exc.status_code <= 599 else 502
                self._send_error_json(status, str(exc))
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
        self._share_worker: Optional[OutboundRelayWorker] = None
        self._running: bool = False
        self._latest_update: Optional[StudioUpdateInfo] = None
        self._update_cancel_event: Optional[threading.Event] = None
        self._update_thread: Optional[threading.Thread] = None
        self._update_stage_dir: Optional[Path] = None
        self._update_status: Dict[str, Any] = {
            "status": "idle",
            "progress_pct": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "stage": "",
            "error": "",
            "target_version": "",
            "can_auto_apply": False,
            "staged_file": "",
        }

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
        cfg = self._get_config()
        if cfg.cloud_share_local_sw and cfg.cloud_access_token and self._share_supported():
            try:
                self._start_or_restart_share_worker(cfg)
            except Exception as exc:
                logger.warning("Failed to auto-start cloud share worker: %s", exc)
        return self.host, bound_port, self.token

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._running = False
            httpd = self._httpd
            http_th = self._http_thread
            share_worker = self._share_worker
            self._httpd = None
            self._http_thread = None
            self._share_worker = None
            update_cancel = self._update_cancel_event
            update_thread = self._update_thread
            jobs = list(self._jobs.values())
            for job in jobs:
                job.cancel_event.set()
                if job.status == "queued":
                    job.status = "cancelled"

        if update_cancel is not None:
            update_cancel.set()

        if share_worker is not None:
            try:
                share_worker.stop(timeout=max(1.0, float(timeout)))
            except Exception as exc:
                logger.debug("Cloud share worker stop error: %s", exc)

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
        if update_thread is not None and update_thread.is_alive():
            update_thread.join(timeout=max(0.2, float(timeout)))

    def _get_config(self) -> StudioConfig:
        with self._lock:
            return dataclasses.replace(self._config)

    def get_update_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._update_status)

    @staticmethod
    def _detect_macos_app_bundle(explicit_path: str = "") -> Optional[Path]:
        raw = str(explicit_path or "").strip()
        if raw:
            cand = Path(raw)
            if cand.is_dir() and cand.suffix == ".app":
                return cand.resolve()
            return None
        try:
            exe = Path(sys.executable).resolve()
        except OSError:
            return None
        for parent in exe.parents:
            if parent.suffix == ".app" and (parent / "Contents" / "Info.plist").is_file():
                return parent
        return None

    def _compute_can_auto_apply(self, staged_file: str, app_bundle_path: str = "") -> bool:
        if not staged_file or not os.path.isfile(staged_file):
            return False
        if sys.platform == "darwin":
            bundle = self._detect_macos_app_bundle(app_bundle_path)
            return bool(bundle is not None and os.access(str(bundle.parent), os.W_OK))
        if sys.platform == "win32":
            return staged_file.lower().endswith(".exe")
        return False

    def check_updates(self, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        cfg = self._get_config()
        raw_source = payload.get("source", cfg.update_source)
        if not isinstance(raw_source, str) or raw_source.strip().lower() not in VALID_UPDATE_SOURCES:
            raise ValueError(
                f"不支持的 update_source: {raw_source!r}（可选: {VALID_UPDATE_SOURCES}）"
            )
        source = raw_source.strip().lower()
        if "include_prereleases" in payload:
            raw_pre = payload["include_prereleases"]
            if not isinstance(raw_pre, bool):
                raise ValueError("include_prereleases 必须是布尔值")
            include_pre = raw_pre
        else:
            include_pre = bool(cfg.include_prereleases)
        ignore_skipped = bool(payload.get("ignore_skipped", False))

        res = check_studio_updates(
            APP_VERSION,
            source=source,
            relay_url=cfg.cloud_relay_url or DEFAULT_RELAY_URL,
            include_prereleases=include_pre,
        )
        latest_dict = res.get("latest")
        latest_version = ""
        if isinstance(latest_dict, dict):
            latest_version = str(latest_dict.get("version") or "").strip()
            with self._lock:
                self._latest_update = StudioUpdateInfo.from_dict(latest_dict)
        else:
            with self._lock:
                self._latest_update = None
        has_update = bool(res.get("has_update", False))
        ignored = bool(
            not ignore_skipped
            and has_update
            and latest_version
            and cfg.ignored_update_version
            and latest_version == cfg.ignored_update_version.strip()
        )
        return {
            "ok": bool(res.get("ok", False)),
            "has_update": has_update,
            "ignored": ignored,
            "current_version": str(res.get("current_version") or APP_VERSION),
            "source_used": str(res.get("source_used") or source),
            "fallback_used": bool(res.get("fallback_used", False)),
            "message": str(res.get("message") or ""),
            "latest": latest_dict,
        }

    def start_update_download(self, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        cfg = self._get_config()
        raw_source = payload.get("source", cfg.update_source)
        if not isinstance(raw_source, str) or raw_source.strip().lower() not in VALID_UPDATE_SOURCES:
            raise ValueError(
                f"不支持的 update_source: {raw_source!r}（可选: {VALID_UPDATE_SOURCES}）"
            )
        source = raw_source.strip().lower()

        with self._lock:
            cur_status = str(self._update_status.get("status") or "")
            if cur_status in ("downloading", "verifying"):
                raise _BridgeHttpError(409, "已有更新包正在下载或校验中")
            if cur_status == "applying":
                raise _BridgeHttpError(409, "更新安装脚本正在启动，请勿重复提交")
            info = self._latest_update
            if info is None:
                raise ValueError("尚未检测到可用更新，请先调用 /local/updates/check")
            prev_stage = self._update_stage_dir
            prev_thread = self._update_thread
            stage_dir = Path(tempfile.mkdtemp(prefix="sw_studio_dl_"))
            cancel_event = threading.Event()
            self._update_cancel_event = cancel_event
            self._update_stage_dir = stage_dir
            self._update_status = {
                "status": "downloading",
                "progress_pct": 0.0,
                "downloaded_bytes": 0,
                "total_bytes": int(info.asset_size or 0),
                "stage": "downloading",
                "error": "",
                "target_version": info.version,
                "can_auto_apply": False,
                "staged_file": "",
            }

        if (
            prev_stage is not None
            and prev_stage != stage_dir
            and (prev_thread is None or not prev_thread.is_alive())
            and prev_stage.exists()
        ):
            shutil.rmtree(prev_stage, ignore_errors=True)

        def _progress_cb(downloaded: int, total: int, stage: str) -> None:
            pct = (float(downloaded) / float(total) * 100.0) if total > 0 else 0.0
            pct = max(0.0, min(100.0, round(pct, 1)))
            with self._lock:
                if cancel_event.is_set() or self._update_cancel_event is not cancel_event:
                    return
                self._update_status["status"] = stage if stage in ("downloading", "verifying") else "downloading"
                self._update_status["stage"] = stage
                self._update_status["downloaded_bytes"] = int(downloaded)
                self._update_status["total_bytes"] = int(total)
                self._update_status["progress_pct"] = pct

        def _worker() -> None:
            try:
                try:
                    staged_path = download_and_verify_update(
                        info,
                        stage_dir,
                        source=source,
                        progress_cb=_progress_cb,
                        cancel_event=cancel_event,
                    )
                except Exception as exc:
                    with self._lock:
                        if self._update_cancel_event is not cancel_event:
                            return
                        if cancel_event.is_set():
                            self._update_status["status"] = "cancelled"
                            self._update_status["error"] = "下载已取消"
                        else:
                            self._update_status["status"] = "error"
                            self._update_status["error"] = str(exc)
                        self._update_status["stage"] = ""
                        self._update_status["can_auto_apply"] = False
                        self._update_status["staged_file"] = ""
                else:
                    can_auto = self._compute_can_auto_apply(str(staged_path))
                    with self._lock:
                        if cancel_event.is_set() or self._update_cancel_event is not cancel_event:
                            return
                        self._update_status["status"] = "ready"
                        self._update_status["stage"] = "ready"
                        self._update_status["progress_pct"] = 100.0
                        self._update_status["error"] = ""
                        self._update_status["staged_file"] = str(staged_path)
                        self._update_status["can_auto_apply"] = can_auto
            finally:
                with self._lock:
                    is_superseded = self._update_stage_dir is not stage_dir
                if is_superseded and stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

        thread = threading.Thread(target=_worker, name="StudioBridge-UpdateDL", daemon=True)
        with self._lock:
            self._update_thread = thread
        thread.start()
        return self.get_update_status()

    def cancel_update_download(self) -> Dict[str, Any]:
        with self._lock:
            ev = self._update_cancel_event
            if ev is not None:
                ev.set()
            if self._update_status.get("status") in ("downloading", "verifying"):
                self._update_status["status"] = "cancelled"
                self._update_status["stage"] = ""
                self._update_status["error"] = "下载已取消"
            return dict(self._update_status)

    def apply_staged_update(self, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = body if isinstance(body, dict) else {}
        with self._lock:
            status = str(self._update_status.get("status") or "")
            if status == "applying":
                raise _BridgeHttpError(409, "更新安装脚本正在启动，请勿重复提交")
            staged_str = str(self._update_status.get("staged_file") or "")
            stage_dir = self._update_stage_dir
            if status != "ready" or not staged_str:
                raise ValueError("尚未有已校验完成的更新包可供安装")
            self._update_status["status"] = "applying"
            self._update_status["stage"] = "applying"

        def _restore_ready() -> None:
            with self._lock:
                if self._update_status.get("status") == "applying":
                    self._update_status["status"] = "ready"
                    self._update_status["stage"] = "ready"

        try:
            staged_path = Path(staged_str)
            if not staged_path.is_file():
                raise FileNotFoundError(f"已暂存更新包不存在: {staged_path}")

            raw_host_pid = payload.get("host_pid", 0)
            host_pid = _safe_int(raw_host_pid, 0)
            app_bundle_path = str(payload.get("app_bundle_path") or "").strip()
            host_exe_path = str(payload.get("host_exe_path") or "").strip()

            if sys.platform == "darwin":
                bundle = self._detect_macos_app_bundle(app_bundle_path)
                if bundle is not None and os.access(str(bundle.parent), os.W_OK):
                    prepare_and_launch_macos_app_update(
                        staged_path,
                        target_app_bundle=bundle,
                        host_pid=host_pid if host_pid > 0 else os.getpid(),
                        bridge_pid=os.getpid(),
                        stage_dir=stage_dir,
                        launch=True,
                    )
                    return {
                        "ok": True,
                        "should_quit": True,
                        "mode": "macos_app",
                        "message": "更新脚本已启动，应用将自动重启并完成替换。",
                    }
                _restore_ready()
                return {
                    "ok": True,
                    "should_quit": False,
                    "mode": "manual",
                    "staged_file": str(staged_path),
                    "message": "当前为开发/未打包运行或目录不可写，请手动打开已校验的更新包完成安装。",
                }

            if sys.platform == "win32" and staged_path.suffix.lower() == ".exe":
                prepare_and_launch_windows_installer_update(
                    staged_path,
                    host_pid=host_pid if host_pid > 0 else os.getpid(),
                    bridge_pid=os.getpid(),
                    relaunch_exe=host_exe_path,
                    stage_dir=stage_dir,
                    launch=True,
                )
                return {
                    "ok": True,
                    "should_quit": True,
                    "mode": "windows_installer",
                    "message": "静默安装程序已启动，应用即将退出并自动更新。",
                }

            _restore_ready()
            return {
                "ok": True,
                "should_quit": False,
                "mode": "manual",
                "staged_file": str(staged_path),
                "message": "请手动运行已校验的更新包完成安装。",
            }
        except Exception:
            _restore_ready()
            raise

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

    def _share_supported(self) -> bool:
        return bool(sys.platform == "win32" or self._local_sw_engine_factory is not None)

    def _build_local_share_worker(
        self,
        cfg: StudioConfig,
        *,
        display_name: str = "",
    ) -> OutboundRelayWorker:
        relay_url = (cfg.cloud_relay_url or DEFAULT_RELAY_URL).rstrip("/")
        node_id = _safe_share_node_id(cfg.cloud_local_node_id)
        eff_display_name = str(display_name or "").strip() or socket.gethostname() or node_id

        def _local_sw_runner(
            kind: str,
            payload: Dict[str, Any],
            log_cb: Callable[[str], None],
            cancel_event: threading.Event,
        ) -> Tuple[Dict[str, Any], Optional[bytes]]:
            if kind == "ingest_dwg":
                return _execute_local_ingest_dwg(payload)
            if kind == "build":
                cur_cfg = self._get_config()
                base_cfg = build_app_config(
                    cur_cfg,
                    output_dir=Path(tempfile.gettempdir()),
                )
                return execute_build_with_engine(
                    payload,
                    base_cfg=base_cfg,
                    headless=bool(cur_cfg.sw_headless_mode),
                    engine_runner=self._run_with_local_sw_engine,
                    log_cb=log_cb,
                    cancel_event=cancel_event,
                )
            raise ValueError(f"Unsupported relay job kind: {kind!r}")

        def _status_provider() -> Dict[str, Any]:
            return {
                "sw_connected": False,
                "sw_message": "本机 SolidWorks 共享在线（按需连接）",
            }

        return OutboundRelayWorker(
            relay_url=relay_url,
            access_token=cfg.cloud_access_token,
            node_id=node_id,
            display_name=eff_display_name,
            headless=bool(cfg.sw_headless_mode),
            parallel=1,
            local_sw_runner=_local_sw_runner,
            status_provider=_status_provider,
        )

    def _stop_share_worker(self, timeout: float = 5.0) -> None:
        with self._lock:
            worker = self._share_worker
            self._share_worker = None
        if worker is not None:
            worker.stop(timeout=timeout)

    def _start_or_restart_share_worker(
        self,
        cfg: StudioConfig,
        *,
        display_name: str = "",
    ) -> OutboundRelayWorker:
        new_worker = self._build_local_share_worker(cfg, display_name=display_name)
        with self._lock:
            old_worker = self._share_worker
            self._share_worker = new_worker
        if old_worker is not None:
            try:
                old_worker.stop(timeout=3.0)
            except Exception as exc:
                logger.debug("Previous share worker stop warning: %s", exc)
        new_worker.start()
        return new_worker

    def _auto_select_online_node_id(
        self,
        nodes: List[Dict[str, Any]],
        current_node_id: str,
        *,
        allow_missing_fallback: bool = False,
    ) -> str:
        node_ids = {str(n.get("node_id") or "") for n in nodes if isinstance(n, dict)}
        cur = str(current_node_id or "").strip()
        if cur and (not allow_missing_fallback or cur in node_ids):
            return cur
        for n in nodes:
            if not isinstance(n, dict) or not n.get("online"):
                continue
            cand = str(n.get("node_id") or "").strip()
            if cand and _CLOUD_NODE_ID_RE.fullmatch(cand):
                return cand
        return cur

    def _resolve_remote_sw_target(self, cfg: StudioConfig) -> Tuple[str, str]:
        if cfg.sw_execution_mode == "cloud":
            if not cfg.cloud_access_token:
                raise ValueError("尚未登录云端账号，请先完成 Casdoor 登录")
            relay_url = validate_remote_url(
                cfg.cloud_relay_url or DEFAULT_RELAY_URL,
                require_non_empty=True,
            )
            node_id = cfg.cloud_node_id.strip()
            if not node_id:
                nodes = CloudRelayClient(relay_url, cfg.cloud_access_token).list_nodes()
                picked = self._auto_select_online_node_id(nodes, "")
                if not picked:
                    raise ValueError(
                        "当前没有在线的云端 SolidWorks 建模节点，请先在 Windows 端开启共享"
                    )
                node_id = picked
                self.update_config({"cloud_node_id": node_id})
            quoted = urllib.parse.quote(validate_node_id(node_id), safe="")
            return f"{relay_url}/relay/v1/nodes/{quoted}", cfg.cloud_access_token
        if cfg.sw_execution_mode == "remote":
            return cfg.sw_remote_url, cfg.sw_remote_token
        raise ValueError(f"不支持远程目标解析的 sw_execution_mode: {cfg.sw_execution_mode!r}")

    def cloud_status(self) -> Dict[str, Any]:
        cfg = self._get_config()
        with self._lock:
            worker = self._share_worker
        if worker is not None:
            share_status = worker.status_snapshot()
        else:
            share_status = {
                "running": False,
                "connected": False,
                "node_id": cfg.cloud_local_node_id,
                "display_name": "",
                "last_error": "",
                "running_jobs": 0,
                "completed_jobs": 0,
                "failed_jobs": 0,
            }
        logged_in = bool(cfg.cloud_access_token)
        return {
            "logged_in": logged_in,
            "relay_url": cfg.cloud_relay_url or DEFAULT_RELAY_URL,
            "user": (
                {
                    "user_id": cfg.cloud_user_id,
                    "display_name": cfg.cloud_user_name,
                    "email": cfg.cloud_user_email,
                }
                if logged_in
                else None
            ),
            "selected_node_id": cfg.cloud_node_id,
            "share_local_sw": bool(cfg.cloud_share_local_sw),
            "share_supported": self._share_supported(),
            "share_status": share_status,
        }

    def cloud_login_start(self, body: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_config()
        raw_relay_url = body.get("relay_url")
        if raw_relay_url is not None and not isinstance(raw_relay_url, str):
            raise ValueError("relay_url 必须是字符串")
        eff_relay_url = (raw_relay_url or "").strip() if raw_relay_url is not None else ""
        if not eff_relay_url:
            eff_relay_url = cfg.cloud_relay_url or DEFAULT_RELAY_URL
        _reject_control_chars(eff_relay_url, "relay_url")
        clean_relay_url = validate_remote_url(eff_relay_url, require_non_empty=True)

        device_name = body.get("device_name", "")
        platform_val = body.get("platform", "")
        role_val = body.get("role", "client")
        if not isinstance(device_name, str) or not isinstance(platform_val, str) or not isinstance(role_val, str):
            raise ValueError("device_name, platform 和 role 必须是字符串")
        _reject_control_chars(device_name, "device_name")
        _reject_control_chars(platform_val, "platform")
        _reject_control_chars(role_val, "role")

        data = CloudRelayClient(clean_relay_url).start_login(
            device_name=device_name,
            platform=platform_val,
            role=role_val,
        )
        self.update_config({"cloud_relay_url": clean_relay_url})
        return {
            "login_id": str(data.get("login_id") or ""),
            "poll_secret": str(data.get("poll_secret") or ""),
            "auth_url": str(data.get("auth_url") or ""),
            "expires_in": _safe_int(data.get("expires_in"), 300),
            "relay_url": clean_relay_url,
        }

    def cloud_login_poll(self, body: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_config()
        login_id = body.get("login_id")
        poll_secret = body.get("poll_secret")
        if not isinstance(login_id, str) or not login_id.strip():
            raise ValueError("login_id 必须是非空字符串")
        if not isinstance(poll_secret, str) or not poll_secret.strip():
            raise ValueError("poll_secret 必须是非空字符串")
        _reject_control_chars(login_id, "login_id")
        _reject_control_chars(poll_secret, "poll_secret")

        raw_relay_url = body.get("relay_url")
        if raw_relay_url is not None and not isinstance(raw_relay_url, str):
            raise ValueError("relay_url 必须是字符串")
        eff_relay_url = (raw_relay_url or "").strip() if raw_relay_url is not None else ""
        if not eff_relay_url:
            eff_relay_url = cfg.cloud_relay_url or DEFAULT_RELAY_URL
        _reject_control_chars(eff_relay_url, "relay_url")
        clean_relay_url = validate_remote_url(eff_relay_url, require_non_empty=True)

        data = CloudRelayClient(clean_relay_url).poll_login(login_id.strip(), poll_secret.strip())
        status = str(data.get("status") or "pending")
        if status != "completed":
            return {
                "status": status,
                "user": None,
                "nodes": [],
                "selected_node_id": cfg.cloud_node_id,
                "config": cfg.to_dict(),
            }

        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("云端中继服务登录完成但未返回有效访问令牌")
        raw_user = data.get("user") if isinstance(data.get("user"), dict) else {}
        user_id = str(raw_user.get("user_id") or "")
        display_name = str(raw_user.get("display_name") or raw_user.get("name") or user_id)
        email = str(raw_user.get("email") or "")

        updates: Dict[str, Any] = {
            "cloud_relay_url": clean_relay_url,
            "cloud_access_token": access_token,
            "cloud_user_id": user_id,
            "cloud_user_name": display_name,
            "cloud_user_email": email,
        }
        if sys.platform != "win32":
            updates["sw_execution_mode"] = "cloud"

        nodes: List[Dict[str, Any]] = []
        try:
            nodes = CloudRelayClient(clean_relay_url, access_token).list_nodes()
        except Exception as exc:
            logger.warning(
                "Failed to fetch cloud nodes after login: %s",
                _sanitize_secret(str(exc), access_token),
            )
            nodes = []

        selected_node_id = self._auto_select_online_node_id(nodes, cfg.cloud_node_id)
        if selected_node_id != cfg.cloud_node_id:
            updates["cloud_node_id"] = selected_node_id

        updated_cfg = self.update_config(updates)
        return {
            "status": "completed",
            "user": {
                "user_id": user_id,
                "display_name": display_name,
                "email": email,
            },
            "nodes": nodes,
            "selected_node_id": selected_node_id,
            "config": updated_cfg,
        }

    def cloud_logout(self) -> Dict[str, Any]:
        self._stop_share_worker(timeout=3.0)
        cfg = self._get_config()
        if cfg.cloud_access_token:
            relay_url = cfg.cloud_relay_url or DEFAULT_RELAY_URL
            try:
                CloudRelayClient(relay_url, cfg.cloud_access_token).logout()
            except Exception as exc:
                logger.debug(
                    "Best-effort cloud logout error: %s",
                    _sanitize_secret(str(exc), cfg.cloud_access_token),
                )
        updated_cfg = self.update_config(
            {
                "cloud_access_token": "",
                "cloud_user_id": "",
                "cloud_user_name": "",
                "cloud_user_email": "",
                "cloud_share_local_sw": False,
                "cloud_node_id": "",
            }
        )
        return {
            "ok": True,
            "status": self.cloud_status(),
            "config": updated_cfg,
        }

    def cloud_list_nodes(self) -> Dict[str, Any]:
        cfg = self._get_config()
        if not cfg.cloud_access_token:
            return {
                "ok": False,
                "nodes": [],
                "selected_node_id": "",
                "error": "尚未登录云端账号",
            }
        relay_url = cfg.cloud_relay_url or DEFAULT_RELAY_URL
        try:
            nodes = CloudRelayClient(relay_url, cfg.cloud_access_token).list_nodes()
        except Exception as exc:
            return {
                "ok": False,
                "nodes": [],
                "selected_node_id": cfg.cloud_node_id,
                "error": _sanitize_secret(str(exc), cfg.cloud_access_token),
            }
        selected = self._auto_select_online_node_id(
            nodes,
            cfg.cloud_node_id,
            allow_missing_fallback=True,
        )
        if selected != cfg.cloud_node_id:
            self.update_config({"cloud_node_id": selected})
        return {
            "ok": True,
            "nodes": nodes,
            "selected_node_id": selected,
            "error": "",
        }

    def cloud_select_node(self, body: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_config()
        if not cfg.cloud_access_token:
            raise ValueError("尚未登录云端账号，请先完成 Casdoor 登录")
        raw_node_id = body.get("node_id")
        if not isinstance(raw_node_id, str):
            raise ValueError("node_id 必须是字符串")
        _reject_control_chars(raw_node_id, "node_id")
        node_id = validate_node_id(raw_node_id)
        relay_url = validate_remote_url(
            cfg.cloud_relay_url or DEFAULT_RELAY_URL,
            require_non_empty=True,
        )
        updated_cfg = self.update_config(
            {"cloud_node_id": node_id, "sw_execution_mode": "cloud"}
        )
        quoted = urllib.parse.quote(node_id, safe="")
        node_base_url = f"{relay_url}/relay/v1/nodes/{quoted}"
        probe = self._probe_remote(
            node_base_url,
            cfg.cloud_access_token,
            cfg.sw_remote_timeout_sec,
        )
        return {
            "ok": bool(probe["ok"]),
            "config": updated_cfg,
            "probe": probe,
        }

    def cloud_set_share(self, body: Dict[str, Any]) -> Dict[str, Any]:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是布尔值")
        raw_display_name = body.get("display_name", "")
        if raw_display_name is None:
            raw_display_name = ""
        if not isinstance(raw_display_name, str):
            raise ValueError("display_name 必须是字符串")
        _reject_control_chars(raw_display_name, "display_name")
        display_name = raw_display_name.strip()

        if enabled:
            cfg = self._get_config()
            if not cfg.cloud_access_token:
                raise ValueError("尚未登录云端账号，请先完成 Casdoor 登录")
            if not self._share_supported():
                raise ValueError("当前非 Windows 系统，无法共享本机 SolidWorks")
            node_id = _safe_share_node_id(cfg.cloud_local_node_id)
            updated_cfg = self.update_config(
                {"cloud_local_node_id": node_id, "cloud_share_local_sw": True}
            )
            fresh_cfg = self._get_config()
            self._start_or_restart_share_worker(fresh_cfg, display_name=display_name)
        else:
            self._stop_share_worker(timeout=3.0)
            updated_cfg = self.update_config({"cloud_share_local_sw": False})

        return {
            "ok": True,
            "status": self.cloud_status(),
            "config": updated_cfg,
        }

    def test_remote(self, body: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_config()
        raw_url = body.get("url")
        raw_token = body.get("token")
        if raw_url is not None and not isinstance(raw_url, str):
            raise ValueError("url 必须是字符串")
        if raw_token is not None and not isinstance(raw_token, str):
            raise ValueError("token 必须是字符串")
        eff_url = (raw_url or "").strip() if raw_url is not None else ""
        if eff_url:
            clean_url = validate_remote_url(eff_url, require_non_empty=True)
            eff_token = raw_token.strip() if raw_token is not None else cfg.sw_remote_token
        elif cfg.sw_execution_mode == "cloud":
            resolved_url, resolved_token = self._resolve_remote_sw_target(cfg)
            clean_url = validate_remote_url(resolved_url, require_non_empty=True)
            eff_token = raw_token.strip() if raw_token is not None else resolved_token
        else:
            clean_url = validate_remote_url(cfg.sw_remote_url, require_non_empty=True)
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
        layout: Optional[CompanionLayout] = None,
        data: Optional[Dict[str, Any]] = None,
        freshness: str = "none",
        *,
        exclude_job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        src = source_path.resolve()
        cfg = self._get_config()
        active_kind = self._active_job_kind_for_source(
            str(src), exclude_job_id=exclude_job_id
        )
        eff_layout = layout or resolve_companion_layout(src)
        has_sidecar = isinstance(data, dict)

        spec_dict: Optional[Dict[str, Any]] = None
        spec_obj: Optional[BlueprintSpec] = None
        if has_sidecar and isinstance(data.get("spec"), dict):
            spec_dict = data["spec"]
            try:
                spec_obj = BlueprintSpec.model_validate(spec_dict)
            except Exception:
                spec_obj = None

        artifacts_raw = data.get("artifacts") if has_sidecar else None
        artifacts = artifacts_raw if isinstance(artifacts_raw, dict) else {}

        def _art(art_key: str) -> str:
            if not has_sidecar:
                return ""
            return _resolve_deliverable_from_payload(data, eff_layout, art_key)

        preview_bp = _art("preview_upright")
        if not preview_bp and src.suffix.lower() in RASTER_EXTS and src.is_file():
            preview_bp = str(src)

        is_non_part = bool(
            (has_sidecar and data.get("manual_non_part")) or is_non_part_spec(spec_obj)
        )
        qa_obj_raw = data.get("qa") if has_sidecar else None
        qa_obj = qa_obj_raw if isinstance(qa_obj_raw, dict) else {}
        qa_status = _normalize_qa_status(
            str(qa_obj.get("status") or (data.get("qa_status") if has_sidecar else "") or "")
        )
        modeling_status = _normalize_modeling_status(
            str((data.get("sw_status") if has_sidecar else "") or "")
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
        theoretical_mass = (_opt_float(data.get("theoretical_mass_kg")) or 0.0) if has_sidecar else 0.0
        calculated_mass = (_opt_float(data.get("calculated_mass_kg")) or 0.0) if has_sidecar else 0.0
        mass_diff_pct = _opt_float(data.get("mass_diff_pct")) if has_sidecar else None

        output_layout = _normalize_output_layout(
            str((data.get("output_layout") if has_sidecar else "") or ""),
            fallback=cfg.output_layout,
        )
        output_dir = str(eff_layout.companion_dir.resolve()) if has_sidecar else ""
        if has_sidecar and output_layout == "centralized":
            cent_dir = _default_centralized_output_dir()
            if cent_dir.exists() or isinstance(data.get("centralized_artifacts"), dict):
                output_dir = str(cent_dir.resolve())
        sc_path_str = str(eff_layout.meta_json_path.resolve()) if has_sidecar else ""
        source_kind = (
            str(data.get("source_kind") or "")
            if (has_sidecar and data.get("source_kind"))
            else _infer_source_kind(src)
        )
        rot_raw = data.get("rotation_deg") if has_sidecar else 0
        rotation_deg = int(rot_raw) % 360 if (isinstance(rot_raw, int) and not isinstance(rot_raw, bool)) else 0
        qa_issues_raw = qa_obj.get("issues")
        qa_issues = list(qa_issues_raw) if isinstance(qa_issues_raw, list) else []

        return {
            "id": _task_id_for_source(src),
            "source_path": str(src),
            "filename": src.name,
            "drawing_number": (
                (spec_obj.drawing_number if spec_obj else "")
                or str((spec_dict or {}).get("drawing_number") or "")
                or (str(data.get("drawing_number") or "") if has_sidecar else "")
            ),
            "part_name": (
                (spec_obj.part_name if spec_obj else "")
                or str((spec_dict or {}).get("part_name") or "")
                or (str(data.get("part_name") or "") if has_sidecar else "")
            ),
            "material": (
                (spec_obj.material if spec_obj else "")
                or str((spec_dict or {}).get("material") or "")
                or (str(data.get("material") or "") if has_sidecar else "")
            ),
            "source_kind": source_kind,
            "status": status,
            "freshness": freshness,
            "rotation_deg": rotation_deg,
            "is_non_part": is_non_part,
            "output_layout": output_layout,
            "output_dir": output_dir,
            "sidecar_path": sc_path_str,
            "preview_blueprint_path": preview_bp,
            "preview_3d_path": _art("preview_3d"),
            "preview_3d_back_path": _art("preview_3d_back"),
            "preview_drw_path": _art("preview_drw"),
            "stl_preview_path": _art("preview_stl"),
            "pdf_path": _art("pdf"),
            "part_path": _art("sldprt"),
            "step_path": _art("step"),
            "drawing_path": _art("slddrw"),
            "dwg_path": _art("dwg"),
            "theoretical_mass_kg": theoretical_mass,
            "calculated_mass_kg": calculated_mass,
            "mass_diff_pct": mass_diff_pct,
            "warnings": warnings,
            "spec_json": json.dumps(spec_dict, ensure_ascii=False, indent=2) if spec_dict is not None else "",
            "custom_script": str(data.get("custom_script") or "") if has_sidecar else "",
            "qa_status": qa_status,
            "qa_score": _opt_int(qa_obj.get("score")),
            "qa_3d_score": _opt_int(qa_obj.get("score_3d")),
            "qa_2d_score": _opt_int(qa_obj.get("score_2d")),
            "qa_summary": str(qa_obj.get("summary") or ""),
            "qa_issues": qa_issues,
            "notes": str(data.get("notes") or "") if has_sidecar else "",
            "updated_at": str(data.get("updated_at") or "") if has_sidecar else "",
        }

    def _load_or_init_sidecar(
        self,
        src: Path,
        *,
        preferred_layout: Optional[str] = None,
    ) -> Tuple[CompanionLayout, Dict[str, Any]]:
        """Return (companion_layout, existing_or_new_payload_dict)."""
        cfg = self._get_config()
        layout = resolve_companion_layout(src)
        existing = load_sidecar_json(src)
        if existing is not None:
            payload = dict(existing)
            if not isinstance(payload.get("artifacts"), dict):
                payload["artifacts"] = {k: "" for k in _SIDECAR_ARTIFACT_KEYS}
            if not isinstance(payload.get("qa"), dict):
                payload["qa"] = _new_sidecar_payload(src)["qa"]
            return layout, payload

        payload = _new_sidecar_payload(src)
        payload["output_layout"] = _normalize_output_layout(
            preferred_layout or cfg.output_layout, fallback="sidecar"
        )
        return layout, payload

    def _dto_for_source(self, src: Path) -> Dict[str, Any]:
        layout = resolve_companion_layout(src)
        data = load_sidecar_json(src)
        freshness = verify_sidecar_freshness(src, data)
        return self._build_task_dto(src, layout, data, freshness)

    def _register_centralized_root_if_needed(self, data: Optional[Dict[str, Any]]) -> None:
        if (
            data is not None
            and _normalize_output_layout(str(data.get("output_layout") or "")) == "centralized"
        ):
            cent_dir = _default_centralized_output_dir()
            if cent_dir.is_dir() and not cent_dir.is_symlink():
                self._register_allowed_root(cent_dir)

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
                            and not entry.layout.companion_dir.is_symlink()
                        ):
                            comp_resolved = entry.layout.companion_dir.resolve()
                            if comp_resolved.is_relative_to(target_resolved):
                                self._register_allowed_root(comp_resolved)
                        self._register_centralized_root_if_needed(entry.data)
                    key = os.path.normcase(str(src_resolved))
                    if key in seen:
                        continue
                    seen.add(key)
                    tasks.append(
                        self._build_task_dto(
                            src_resolved,
                            entry.layout,
                            entry.data,
                            entry.freshness,
                        )
                    )
            elif target.is_file() and target.suffix.lower() in ALL_SUPPORTED_EXTS:
                src_resolved = target.resolve()
                if not target.is_symlink():
                    self._register_allowed_root(src_resolved.parent)
                    layout = resolve_companion_layout(src_resolved)
                    data = load_sidecar_json(src_resolved)
                    if data is not None and not layout.companion_dir.is_symlink():
                        comp_resolved = layout.companion_dir.resolve()
                        if comp_resolved.is_relative_to(src_resolved.parent):
                            self._register_allowed_root(comp_resolved)
                    self._register_centralized_root_if_needed(data)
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

        layout, payload = self._load_or_init_sidecar(src)
        ok_dir, err_dir = ensure_companion_dirs(layout)
        if not ok_dir:
            raise RuntimeError(f"无法创建伴生输出目录: {err_dir}")
        self._register_allowed_root(src.parent)
        self._register_allowed_root(layout.companion_dir)
        old_rot_raw = payload.get("rotation_deg", 0)
        old_rot = int(old_rot_raw) if (isinstance(old_rot_raw, int) and not isinstance(old_rot_raw, bool)) else 0
        new_rot = (old_rot + delta_deg) % 360

        out_png = layout.preview_upright_png
        tmp_png = (
            out_png.parent
            / f".{out_png.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        artifacts = dict(payload.get("artifacts") or {})
        try:
            if src.suffix.lower() in RASTER_EXTS:
                save_oriented_copy(str(src), str(tmp_png), rotation_cw_deg=new_rot)
            else:
                existing_up = _safe_resolve_under(
                    layout.companion_dir, str(artifacts.get("preview_upright") or "")
                )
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

        file_size, mtime_ns = _stat_source_meta(src)
        artifacts["preview_upright"] = _to_posix_relpath(out_png, layout.companion_dir)
        payload["source_filename"] = src.name
        payload["source_sha256"] = compute_file_sha256(src)
        payload["file_size"] = file_size
        payload["mtime_ns"] = mtime_ns
        payload["rotation_deg"] = new_rot
        payload["artifacts"] = artifacts
        _ensure_sidecar_saved(layout, payload)
        saved = load_sidecar_json(src) or payload
        freshness = verify_sidecar_freshness(src, saved)
        return {
            "ok": True,
            "task": self._build_task_dto(src, layout, saved, freshness),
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

        layout, payload = self._load_or_init_sidecar(src)
        ok_dir, err_dir = ensure_companion_dirs(layout)
        if not ok_dir:
            raise RuntimeError(f"无法创建伴生输出目录: {err_dir}")
        self._register_allowed_root(src.parent)
        self._register_allowed_root(layout.companion_dir)

        eff_spec = parsed_spec
        if eff_spec is None and isinstance(payload.get("spec"), dict):
            try:
                eff_spec = BlueprintSpec.model_validate(payload["spec"])
            except Exception:
                eff_spec = None

        theoretical_mass = _opt_float(payload.get("theoretical_mass_kg")) or 0.0
        warnings: List[str] = []
        if eff_spec is not None:
            val_res = validate_blueprint_spec(eff_spec)
            theoretical_mass = float(val_res.estimated_mass_kg or 0.0)
            warnings = list(val_res.warnings or [])

        calc_mass = _opt_float(payload.get("calculated_mass_kg")) or 0.0
        mass_diff_pct = _compute_mass_diff_pct(calc_mass, theoretical_mass)
        file_size, mtime_ns = _stat_source_meta(src)

        payload["source_filename"] = src.name
        payload["source_sha256"] = compute_file_sha256(src)
        payload["file_size"] = file_size
        payload["mtime_ns"] = mtime_ns
        if parsed_spec is not None:
            payload["spec"] = parsed_spec.model_dump(mode="json")
            payload["drawing_number"] = parsed_spec.drawing_number
            payload["part_name"] = parsed_spec.part_name
            payload["material"] = parsed_spec.material
            payload["analyze_status"] = "已完成"
        if eff_spec is not None:
            payload["manual_non_part"] = is_non_part_spec(eff_spec)
        payload["theoretical_mass_kg"] = theoretical_mass
        payload["mass_diff_pct"] = mass_diff_pct
        if custom_script is not None:
            payload["custom_script"] = custom_script
        if notes is not None:
            payload["notes"] = notes

        _ensure_sidecar_saved(layout, payload)
        saved = load_sidecar_json(src) or payload
        freshness = verify_sidecar_freshness(src, saved)
        return {
            "ok": True,
            "task": self._build_task_dto(src, layout, saved, freshness),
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
            remote_url = ""
            remote_token = ""
            try:
                if cfg.sw_execution_mode == "cloud":
                    if cfg.cloud_access_token:
                        remote_url, remote_token = self._resolve_remote_sw_target(cfg)
                elif cfg.sw_remote_url:
                    remote_url, remote_token = self._resolve_remote_sw_target(cfg)
            except Exception as exc:
                log_cb(f"云端/远程 DWG 节点暂不可用，回退至本地解析: {exc}")
                remote_url = ""
            if remote_url:
                try:
                    log_cb("尝试通过远程 SW 建模机转码 DWG...")
                    target_cfg = dataclasses.replace(
                        cfg,
                        sw_remote_url=remote_url,
                        sw_remote_token=remote_token,
                    )
                    app_cfg = build_app_config(target_cfg, output_dir=tmp_dir)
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
        layout: CompanionLayout,
        payload: Dict[str, Any],
        cfg: StudioConfig,
        tmp_dir: Path,
        cancel_event: threading.Event,
        log_cb: Callable[[str], None],
    ) -> Dict[str, Any]:
        sc_dir = layout.companion_dir
        artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else {}
        prev_drw = _safe_resolve_under(sc_dir, str(artifacts.get("preview_drw") or ""))
        prev_3d = _safe_resolve_under(sc_dir, str(artifacts.get("preview_3d") or ""))
        prev_3d_back = _safe_resolve_under(sc_dir, str(artifacts.get("preview_3d_back") or ""))
        if not prev_drw and not prev_3d:
            raise ValueError("缺少可对比的 2D/3D 预览图，请先完成建模")

        orig_img = _safe_resolve_under(sc_dir, str(artifacts.get("preview_upright") or ""))
        orig_rot = 0
        rot_raw = payload.get("rotation_deg", 0)
        stored_rot = int(rot_raw) if (isinstance(rot_raw, int) and not isinstance(rot_raw, bool)) else 0
        if not orig_img:
            if src.suffix.lower() in RASTER_EXTS:
                orig_img = str(src)
                orig_rot = stored_rot
            else:
                ing = ingest_source_file(str(src), str(tmp_dir))
                orig_img = ing.render_png_path
                orig_rot = stored_rot
        if not orig_img or not os.path.isfile(orig_img):
            raise ValueError("无法获取原始蓝图预览图用于质检")

        spec_obj: Optional[BlueprintSpec] = None
        if isinstance(payload.get("spec"), dict):
            try:
                spec_obj = BlueprintSpec.model_validate(payload["spec"])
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
        prev_qa = payload.get("qa") if isinstance(payload.get("qa"), dict) else {}
        qa_status_zh = "质检通过" if report.passed else "质检未通过"
        updated_payload = dict(payload)
        updated_payload["qa_status"] = qa_status_zh
        updated_payload["qa"] = {
            "status": qa_status_zh,
            "score": report.score,
            "score_3d": report.geometry_3d_score,
            "score_2d": report.drawing_2d_score,
            "orig_dim_count": report.orig_dim_count,
            "gen_dim_count": report.gen_dim_count,
            "repair_round": int(prev_qa.get("repair_round") or 0),
            "reannotate_round": int(prev_qa.get("reannotate_round") or 0),
            "summary": report.summary,
            "issues": [issue.model_dump(mode="json") for issue in report.issues],
            "last_issues": str(prev_qa.get("last_issues") or ""),
        }
        _ensure_sidecar_saved(layout, updated_payload)
        log_cb(f"质检完成: {'通过' if report.passed else '未通过'} ({report.score}/100)")
        return load_sidecar_json(src) or updated_payload

    def submit_analyze_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        repair_feedback = body.get("repair_feedback", "")
        if not isinstance(repair_feedback, str):
            raise ValueError("repair_feedback 必须是字符串")
        self._register_allowed_root(src.parent)

        def _runner(job: _StudioJob, log_cb: Callable[[str], None]) -> Dict[str, Any]:
            cfg = self._get_config()
            layout, payload = self._load_or_init_sidecar(src)
            ok_dir, err_dir = ensure_companion_dirs(layout)
            if not ok_dir:
                raise RuntimeError(f"无法创建伴生输出目录: {err_dir}")
            self._register_allowed_root(layout.companion_dir)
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
                if isinstance(payload.get("spec"), dict):
                    try:
                        prev_spec = BlueprintSpec.model_validate(payload["spec"])
                    except Exception:
                        prev_spec = None

                bom_hint: Dict[str, Any] = {}
                if ing.vector_summary:
                    bom_hint["vector_summary"] = ing.vector_summary
                if ing.title_block_attrs:
                    bom_hint["title_block_attrs"] = dict(ing.title_block_attrs)
                if getattr(ing, "part_crop_png_path", ""):
                    bom_hint["part_crop_path"] = ing.part_crop_png_path

                cur_rot_raw = payload.get("rotation_deg", 0)
                cur_rot = int(cur_rot_raw) if (isinstance(cur_rot_raw, int) and not isinstance(cur_rot_raw, bool)) else 0

                app_cfg = build_app_config(cfg, output_dir=tmp_dir)
                agent = self._agent_factory(app_cfg)
                log_cb(f"正在调用 {cfg.ai_engine} 识图...")
                spec_raw, applied_rot = _call_accepting_kwargs(
                    agent.analyze_blueprint,
                    ing.render_png_path,
                    current_rotation_deg=cur_rot,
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
                    norm_rot = cur_rot

                artifacts = dict(payload.get("artifacts") or {})
                for k in _SIDECAR_ARTIFACT_KEYS:
                    artifacts.setdefault(k, "")

                if norm_rot != 0 or src.suffix.lower() not in RASTER_EXTS:
                    tmp_up = (
                        layout.preview_dir
                        / f".upright_{os.getpid()}_{uuid.uuid4().hex[:6]}.png"
                    )
                    try:
                        save_oriented_copy(
                            ing.render_png_path,
                            str(tmp_up),
                            rotation_cw_deg=norm_rot,
                        )
                        os.replace(str(tmp_up), str(layout.preview_upright_png))
                    except Exception:
                        if tmp_up.exists():
                            try:
                                tmp_up.unlink()
                            except OSError:
                                pass
                        raise
                    artifacts["preview_upright"] = _to_posix_relpath(
                        layout.preview_upright_png, layout.companion_dir
                    )

                if ing.dxf_path and os.path.isfile(ing.dxf_path):
                    _move_file_atomic(
                        Path(ing.dxf_path),
                        layout.preview_dxf_path,
                        forbidden_target=src,
                    )
                    artifacts["dxf"] = _to_posix_relpath(
                        layout.preview_dxf_path, layout.companion_dir
                    )

                val_res = validate_blueprint_spec(spec)
                theo_mass = float(val_res.estimated_mass_kg or 0.0)
                calc_mass = _opt_float(payload.get("calculated_mass_kg")) or 0.0
                mass_diff = _compute_mass_diff_pct(calc_mass, theo_mass)
                merged_warnings = list(spec.warnings)
                for w in val_res.warnings:
                    if w not in merged_warnings:
                        merged_warnings.append(w)
                if merged_warnings != list(spec.warnings):
                    spec = spec.model_copy(update={"warnings": merged_warnings})

                file_size, mtime_ns = _stat_source_meta(src)
                updated_payload = dict(payload)
                updated_payload.update(
                    {
                        "source_filename": src.name,
                        "source_sha256": compute_file_sha256(src),
                        "file_size": file_size,
                        "mtime_ns": mtime_ns,
                        "rotation_deg": norm_rot,
                        "drawing_number": spec.drawing_number,
                        "part_name": spec.part_name,
                        "material": spec.material,
                        "analyze_status": "已完成",
                        "spec": spec.model_dump(mode="json"),
                        "theoretical_mass_kg": theo_mass,
                        "mass_diff_pct": mass_diff,
                        "artifacts": artifacts,
                        "source_kind": ing.source_kind or _infer_source_kind(src),
                        "vector_summary": ing.vector_summary or str(payload.get("vector_summary") or ""),
                        "title_block_attrs": dict(
                            ing.title_block_attrs or payload.get("title_block_attrs") or {}
                        ),
                        "manual_non_part": is_non_part_spec(spec),
                    }
                )
                _ensure_sidecar_saved(layout, updated_payload)
                log_cb(f"识图完成: {spec.drawing_number} {spec.part_name}".strip())
                saved = load_sidecar_json(src) or updated_payload
                freshness = verify_sidecar_freshness(src, saved)
                return self._build_task_dto(
                    src, layout, saved, freshness, exclude_job_id=job.job_id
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
            layout = resolve_companion_layout(src)
            payload = load_sidecar_json(src)
            if payload is None:
                raise ValueError("尚未生成识图结果 (.bp2sw.json)，请先执行识图")
            if not isinstance(payload.get("spec"), dict):
                raise ValueError("sidecar 缺少 BlueprintSpec，请先执行识图")
            spec = BlueprintSpec.model_validate(payload["spec"])
            if is_non_part_spec(spec):
                raise ValueError("非零件图无需执行 SolidWorks 建模")
            remote_url = ""
            remote_token = ""
            if cfg.sw_execution_mode == "local":
                if sys.platform != "win32" and self._local_sw_engine_factory is None:
                    raise ValueError(
                        "当前非 Windows 系统，无法使用本机 SolidWorks 模式，请切换为远程 SW 建模机模式"
                    )
            else:
                remote_url, remote_token = self._resolve_remote_sw_target(cfg)
                if not remote_url:
                    raise ValueError("尚未配置远程 SolidWorks 建模机地址，请先配对或设置 sw_remote_url")

            ok_dir, err_dir = ensure_companion_dirs(layout)
            if not ok_dir:
                raise RuntimeError(f"无法创建伴生输出目录: {err_dir}")

            eff_output_layout = _normalize_output_layout(
                str(payload.get("output_layout") or ""), fallback=cfg.output_layout
            )
            use_centralized = eff_output_layout == "centralized"
            central_root = _default_centralized_output_dir()
            if use_centralized:
                if central_root.is_symlink():
                    raise RuntimeError("集中输出目录为符号链接，已拒绝写入")
                central_root.mkdir(parents=True, exist_ok=True)
                self._register_allowed_root(central_root)
            self._register_allowed_root(layout.companion_dir)

            artifacts_existing = payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else {}
            source_dxf_path = _safe_resolve_under(
                layout.companion_dir, str(artifacts_existing.get("dxf") or "")
            )
            existing_part_path = (
                _resolve_deliverable_from_payload(payload, layout, "sldprt")
                if repair_mode == "reannotate_2d"
                else ""
            )
            custom_script = str(payload.get("custom_script") or "")

            with tempfile.TemporaryDirectory(prefix="bp2sw_build_") as tmp_str:
                staging_dir = Path(tmp_str)
                eff_cfg = (
                    dataclasses.replace(
                        cfg,
                        sw_remote_url=remote_url,
                        sw_remote_token=remote_token,
                    )
                    if cfg.sw_execution_mode in ("cloud", "remote")
                    else cfg
                )
                app_cfg = build_app_config(
                    eff_cfg,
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
                                layout.slddrw_path.stem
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
                        return _call_accepting_kwargs(
                            engine.build_part_and_drawing,
                            spec,
                            custom_script=custom_script,
                            source_dxf_path=source_dxf_path,
                            source_path=str(src),
                            log_cb=log_cb,
                        )

                    out = self._run_with_local_sw_engine(app_cfg, _run_local)
                else:
                    client = self._sw_client_factory(app_cfg)
                    log_cb(f"正在派发远程 SW 建模 ({repair_mode}): {src.name}")
                    out = _call_accepting_kwargs(
                        client.build_part_and_drawing,
                        app_cfg,
                        spec,
                        custom_script=custom_script,
                        source_dxf_path=source_dxf_path,
                        source_path=str(src),
                        log_cb=log_cb,
                        repair_mode=repair_mode,
                        existing_part_path=existing_part_path,
                        cancel_event=job.cancel_event,
                    )
                if job.cancel_event.is_set():
                    raise RuntimeError("任务已取消")

                # Move deliverables into companion_dir (sidecar) or centralized_output_dir.
                stem = layout.sldprt_path.stem
                if use_centralized:
                    parts_dest = central_root / "parts"
                    drws_dest = central_root / "drawings"
                    if parts_dest.is_symlink() or drws_dest.is_symlink():
                        raise RuntimeError("集中输出子目录为符号链接，已拒绝写入")
                    deliverable_targets: Dict[str, Path] = {
                        "sldprt": parts_dest / f"{stem}.SLDPRT",
                        "step": parts_dest / f"{stem}.STEP",
                        "slddrw": drws_dest / f"{stem}.SLDDRW",
                        "pdf": drws_dest / f"{stem}.pdf",
                        "dwg": drws_dest / f"{stem}.dwg",
                    }
                else:
                    deliverable_targets = {
                        "sldprt": layout.sldprt_path,
                        "step": layout.step_path,
                        "slddrw": layout.slddrw_path,
                        "pdf": layout.pdf_path,
                        "dwg": layout.dwg_path,
                    }

                artifacts = dict(artifacts_existing)
                for k in _SIDECAR_ARTIFACT_KEYS:
                    artifacts.setdefault(k, "")
                centralized_artifacts: Dict[str, str] = (
                    dict(payload.get("centralized_artifacts") or {})
                    if use_centralized and isinstance(payload.get("centralized_artifacts"), dict)
                    else {}
                )

                role_targets: List[Tuple[str, str, Path, bool]] = [
                    ("sldprt", out.part_path, deliverable_targets["sldprt"], bool(cfg.export_sldprt)),
                    ("step", out.step_path, deliverable_targets["step"], bool(cfg.export_step)),
                    ("slddrw", out.drawing_path, deliverable_targets["slddrw"], bool(cfg.export_slddrw)),
                    ("pdf", out.pdf_path, deliverable_targets["pdf"], bool(cfg.export_pdf)),
                    ("dwg", out.dwg_path, deliverable_targets["dwg"], bool(cfg.export_dwg)),
                    ("preview_stl", getattr(out, "stl_preview_path", ""), layout.preview_stl_path, True),
                    ("preview_3d", out.preview_3d_path, layout.preview_3d_png, True),
                    ("preview_3d_back", out.preview_3d_back_path, layout.preview_3d_back_png, True),
                    ("preview_drw", out.preview_drw_path, layout.preview_drw_png, True),
                ]
                for art_key, raw_src_p, dst_p, should_save in role_targets:
                    if not should_save or not raw_src_p:
                        continue
                    cand_src = Path(raw_src_p)
                    if not cand_src.is_file():
                        continue
                    if dst_p.is_symlink() or dst_p.parent.is_symlink():
                        raise RuntimeError(f"输出目标为符号链接，已拒绝写入: {dst_p.name}")
                    # For reannotate_2d, existing_part_path may already reside at dst_p.
                    if os.path.normcase(str(cand_src.resolve())) != os.path.normcase(str(dst_p.resolve())):
                        _move_file_atomic(cand_src, dst_p, forbidden_target=src)
                    if use_centralized and art_key in _DELIVERABLE_ART_KEYS:
                        centralized_artifacts[art_key] = _to_posix_relpath(dst_p, central_root)
                        artifacts[art_key] = ""
                    else:
                        artifacts[art_key] = _to_posix_relpath(dst_p, layout.companion_dir)

                val_res = validate_blueprint_spec(spec)
                theo_mass = float(
                    val_res.estimated_mass_kg or _opt_float(payload.get("theoretical_mass_kg")) or 0.0
                )
                calc_mass = float(out.calculated_mass_kg or 0.0)
                mass_diff = _compute_mass_diff_pct(calc_mass, theo_mass)

                updated_payload = dict(payload)
                updated_payload.update(
                    {
                        "sw_status": "已完成",
                        "calculated_mass_kg": calc_mass,
                        "theoretical_mass_kg": theo_mass,
                        "mass_diff_pct": mass_diff,
                        "custom_script": custom_script,
                        "failed_boss_count": int(getattr(out, "failed_boss_count", 0) or 0),
                        "failed_cut_count": int(out.failed_cut_count or 0),
                        "failed_feature_details": list(getattr(out, "failed_feature_details", None) or []),
                        "unconsumed_sketch_count": int(out.unconsumed_sketch_count or 0),
                        "drawing_only": bool(out.drawing_only),
                        "artifacts": artifacts,
                        "output_layout": eff_output_layout,
                    }
                )
                if use_centralized:
                    updated_payload["centralized_artifacts"] = centralized_artifacts
                _ensure_sidecar_saved(layout, updated_payload)
                dest_label = central_root if use_centralized else layout.companion_dir
                log_cb(f"建模完成，结果已写入: {dest_label}")

                if cfg.auto_qa_after_sw and (
                    artifacts.get("preview_drw") or artifacts.get("preview_3d")
                ):
                    try:
                        updated_payload = self._run_qa_internal(
                            src,
                            layout,
                            updated_payload,
                            cfg,
                            staging_dir,
                            job.cancel_event,
                            log_cb,
                        )
                    except Exception as exc:
                        log_cb(f"自动质检失败（建模产物已保留）: {exc}")

                saved = load_sidecar_json(src) or updated_payload
                freshness = verify_sidecar_freshness(src, saved)
                return self._build_task_dto(
                    src, layout, saved, freshness, exclude_job_id=job.job_id
                )

        return self._register_and_start_job("build", src, _runner)

    def submit_qa_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        src = _validate_existing_file(body.get("source_path"))
        self._register_allowed_root(src.parent)

        def _runner(job: _StudioJob, log_cb: Callable[[str], None]) -> Dict[str, Any]:
            cfg = self._get_config()
            layout = resolve_companion_layout(src)
            payload = load_sidecar_json(src)
            if payload is None:
                raise ValueError("尚未生成 sidecar 文件，请先完成识图与建模")
            self._register_allowed_root(layout.companion_dir)
            with tempfile.TemporaryDirectory(prefix="bp2sw_qa_") as tmp_str:
                updated_payload = self._run_qa_internal(
                    src,
                    layout,
                    payload,
                    cfg,
                    Path(tmp_str),
                    job.cancel_event,
                    log_cb,
                )
                saved = load_sidecar_json(src) or updated_payload
                freshness = verify_sidecar_freshness(src, saved)
                return self._build_task_dto(
                    src, layout, saved, freshness, exclude_job_id=job.job_id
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


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _configure_utf8_stdio()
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
