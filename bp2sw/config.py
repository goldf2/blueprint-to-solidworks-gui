"""Persistent application configuration."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .model_router import AUTO_MODEL_SENTINEL, normalize_model_setting
from .platform_utils import default_sw_execution_mode


def canonicalize_path(path: str | os.PathLike[str]) -> str:
    """Canonicalize a filesystem path, resolving Windows 8.3 short names and relative segments."""
    if isinstance(path, str):
        raw = path
    elif isinstance(path, os.PathLike):
        try:
            fs_val = os.fspath(path)
        except (TypeError, ValueError):
            return ""
        if not isinstance(fs_val, str):
            return ""
        raw = fs_val
    else:
        return ""
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned:
        return ""
    try:
        return str(Path(cleaned).resolve())
    except (OSError, ValueError):
        try:
            return os.path.abspath(cleaned)
        except (OSError, ValueError):
            return ""


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to `path` via a unique same-dir temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


CONFIG_PATH = Path.home() / ".bp2sw_gui_config.json"

AI_ENGINES: Dict[str, str] = {
    "antigravity_cli": "Antigravity 自动并发 (订阅套餐·免粘贴)",
    "antigravity_bridge": "Antigravity 对话协作 (手动触发桥接)",
    "gemini_api": "Gemini API Key (Google AI Studio)",
    "openai_api": "OpenAI / GPT 兼容 API (官方/中转/本地)",
    "codex_cli": "Codex CLI 自动并发 (ChatGPT 订阅·免 Key)",
}

SW_LAUNCH_POLICIES: Dict[str, str] = {
    "attach_or_spawn": "优先复用已运行的 SW，否则后台静默启动 (推荐)",
    "spawn_dedicated": "独立拉起无头 SW 实例 (DispatchEx · SaaS 隔离)",
}

SW_EXECUTION_MODES: Dict[str, str] = {
    "local": "本机 SolidWorks（按需连接）",
    "remote": "远程 SW 建模机（局域网 HTTP 派发）",
    "disabled": "仅识图与工艺模式（免 SW / 不连接）",
}

SW_MIN_SUPPORTED_YEAR: int = 2016
SW_MAX_SUPPORTED_YEAR: int = 2026
SW_SUPPORTED_YEARS: Tuple[int, ...] = tuple(
    range(SW_MAX_SUPPORTED_YEAR, SW_MIN_SUPPORTED_YEAR - 1, -1)
)
SW_PREFERRED_VERSIONS: Dict[str, str] = {
    "auto": "自动检测（优先已运行 / 最新已安装）",
    **{str(y): f"SolidWorks {y} (v{y - 1992})" for y in SW_SUPPORTED_YEARS},
}

OUTPUT_LAYOUT_MODES: Dict[str, str] = {
    "centralized": "集中输出目录（按 01_三维模型 / 03_工程图 分类）",
    "sidecar": "原图同名子文件夹（原图旁自动建 <图名>/ 与 .bp2sw.json）",
}

QA_ACCEPTANCE_MODES: Dict[str, str] = {
    "3d_and_2d": "3D + 2D 工程图全检（综合与工程图均须达标）",
    "3d_only": "仅验收 3D 模型（3D 得分达标即通过，2D 仅作参考）",
}

AVAILABLE_GEMINI_MODELS: List[str] = [
    AUTO_MODEL_SENTINEL,
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-helium",
    "gemini-3.5-flash-lite",
]

AVAILABLE_OPENAI_MODELS: List[str] = [
    AUTO_MODEL_SENTINEL,
    "gpt-5.4",
    "gpt-5.2",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4o",
    "o4-mini",
]

AVAILABLE_CODEX_MODELS: List[str] = [
    AUTO_MODEL_SENTINEL,
    "",
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2",
    "o4-mini",
]

DEFAULT_AGY_MODEL: str = "gemini-helium-medium"

AVAILABLE_AGY_MODELS: List[str] = [
    AUTO_MODEL_SENTINEL,
    "gemini-helium-medium",
    "gemini-helium-low",
    "gemini-4-neon-low",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-hydrogen-medium",
    "",
]

AVAILABLE_AGY_AGENTS: List[str] = ["blueprint-reader", ""]
AVAILABLE_AGY_QA_AGENTS: List[str] = ["drawing-qa-critic", ""]
AVAILABLE_AGY_SCRIPT_AGENTS: List[str] = ["sw-script-generator", ""]

AVAILABLE_RESOLUTIONS: List[str] = ["high", "ultra_high", "medium", "low"]
AVAILABLE_THINKING_LEVELS: List[str] = ["medium", "high", "low", "minimal"]


DEFAULT_PART_TEMPLATE = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_part.prtdot"
DEFAULT_DRAWING_A3_TEMPLATE = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_a3.drwdot"
DEFAULT_DRAWING_A4_TEMPLATE = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_a4.drwdot"

_SW_REVISION_MAJOR_RE = re.compile(r"^\s*(\d+)(?:\.\d+)*\b")
_SW_YEAR_DIR_RE = re.compile(r"^solidworks\s+(\d{4})$", re.IGNORECASE)
_STANDARD_SW_TPL_RE = re.compile(
    r"(?:^|[\\/])programdata[\\/]+solidworks[\\/]+solidworks\s+(\d{4})[\\/]+templates(?:[\\/]|$)",
    re.IGNORECASE,
)

_TEMPLATE_PATTERNS: Dict[str, Tuple[str, ...]] = {
    "part": ("gb_part.prtdot", "part.prtdot", "零件.prtdot", "*.prtdot"),
    "a3": ("gb_a3.drwdot", "*a3*.drwdot", "drawing.drwdot", "工程图.drwdot", "*.drwdot"),
    "a4": (
        "gb_a4.drwdot",
        "gb_a4p.drwdot",
        "*a4*.drwdot",
        "drawing.drwdot",
        "工程图.drwdot",
        "*.drwdot",
    ),
}


def solidworks_year_from_revision(revision: str) -> Optional[int]:
    """Map a SolidWorks COM RevisionNumber (e.g. '34.0.0') to release year (2026)."""
    if not revision or not isinstance(revision, str):
        return None
    match = _SW_REVISION_MAJOR_RE.match(revision)
    if not match:
        return None
    major = int(match.group(1))
    if 24 <= major <= 60:
        return major + 1992
    return None


def solidworks_major_from_year(year: int) -> Optional[int]:
    """Map a SolidWorks release year (2016..2052) to COM major version (24..60)."""
    if isinstance(year, bool) or not isinstance(year, int):
        return None
    if SW_MIN_SUPPORTED_YEAR <= year <= 2052:
        return year - 1992
    return None


def solidworks_year_from_template_path(path_str: str) -> Optional[int]:
    """Extract release year from a standard ProgramData SolidWorks template path, else None."""
    cleaned = (path_str or "").strip()
    if not cleaned:
        return None
    match = _STANDARD_SW_TPL_RE.search(cleaned)
    if not match:
        return None
    return int(match.group(1))


def is_standard_sw_template_path(path_str: str) -> bool:
    """Return True if path_str is blank or matches standard ProgramData SolidWorks templates."""
    cleaned = (path_str or "").strip()
    if not cleaned:
        return True
    return bool(_STANDARD_SW_TPL_RE.search(cleaned))


def _pick_template(files: List[Path], patterns: Tuple[str, ...]) -> Optional[Path]:
    for pat in patterns:
        pat_l = pat.lower()
        for candidate in files:
            if fnmatch.fnmatchcase(candidate.name.lower(), pat_l):
                return candidate
    return None


def detect_solidworks_templates(
    preferred_year: Optional[int] = None,
    program_data_dir: Optional[Path] = None,
    max_year: Optional[int] = None,
) -> Dict[str, str]:
    """Scan ProgramData\\SOLIDWORKS\\SOLIDWORKS <YYYY>\\templates for local template files."""
    base_pd = (
        Path(program_data_dir)
        if program_data_dir is not None
        else Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    )
    sw_root = base_pd / "SOLIDWORKS"
    result: Dict[str, str] = {"year": ""}
    if not sw_root.is_dir():
        return result

    version_dirs: List[Tuple[int, Path]] = []
    for child in sw_root.iterdir():
        if not child.is_dir():
            continue
        m = _SW_YEAR_DIR_RE.match(child.name)
        if not m:
            continue
        year_val = int(m.group(1))
        if max_year is not None and year_val > max_year:
            continue
        tpl_dir = child / "templates"
        if tpl_dir.is_dir():
            version_dirs.append((year_val, tpl_dir))

    version_dirs.sort(key=lambda item: item[0], reverse=True)
    if preferred_year is not None:
        preferred = [item for item in version_dirs if item[0] == preferred_year]
        others = [item for item in version_dirs if item[0] != preferred_year]
        version_dirs = preferred + others

    for year, tpl_dir in version_dirs:
        direct_files = sorted(
            (p for p in tpl_dir.iterdir() if p.is_file()),
            key=lambda p: p.name.lower(),
        )
        nested_files: Optional[List[Path]] = None
        dir_matched = False

        for role, patterns in _TEMPLATE_PATTERNS.items():
            if role in result:
                continue
            chosen = _pick_template(direct_files, patterns)
            if chosen is None:
                if nested_files is None:
                    nested_files = sorted(
                        (p for p in tpl_dir.rglob("*") if p.is_file() and p.parent != tpl_dir),
                        key=lambda p: str(p).lower(),
                    )
                chosen = _pick_template(nested_files, patterns)
            if chosen is not None:
                result[role] = str(chosen)
                dir_matched = True

        if dir_matched and not result["year"]:
            result["year"] = str(year)
        if all(role in result for role in _TEMPLATE_PATTERNS):
            break

    return result


def _default_template_path(role: str, fallback: str) -> str:
    found = detect_solidworks_templates().get(role, "")
    return found if found else fallback


@dataclass
class AppConfig:
    theme: str = "dark_cad"
    ai_engine: str = "antigravity_cli"
    agy_cli_path: str = str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    agy_model: str = ""
    agy_script_model: str = ""
    agy_effort: str = "high"
    agy_agent: str = "blueprint-reader"
    agy_qa_agent: str = "drawing-qa-critic"
    agy_script_agent: str = "sw-script-generator"
    pregenerate_custom_script_on_analyze: bool = False

    gemini_api_key: str = ""
    gemini_base_url: str = ""
    http_proxy: str = ""
    gemini_model: str = "gemini-4-neon"
    qa_model: str = "gemini-helium"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-5.4"
    openai_script_model: str = ""
    openai_qa_model: str = ""
    codex_cli_path: str = "codex"
    codex_model: str = ""
    codex_script_model: str = ""
    codex_qa_model: str = ""
    media_resolution: str = "high"
    thinking_level: str = "medium"
    max_gemini_workers: int = 4
    timeout_ms: int = 240000
    auto_build_sw_after_analyze: bool = False
    auto_qa_after_sw: bool = False
    auto_check_updates: bool = True
    include_prerelease_updates: bool = False
    auto_repair_script_retries: int = 2
    auto_spec_self_check_retries: int = 1
    auto_qa_repair_rounds: int = 2
    qa_pass_score_threshold: int = 85
    qa_acceptance_mode: str = "3d_and_2d"
    auto_escalate_stubborn_rework: bool = True

    output_dir: str = str(
        Path.home() / "Documents" / "Blueprint2SolidWorks_Output"
    )
    output_layout_mode: str = "centralized"
    use_type_subfolders: bool = True
    parts_output_dir: str = ""
    drawings_output_dir: str = ""
    export_sldprt: bool = True
    export_step: bool = False
    export_slddrw: bool = True
    export_pdf: bool = True
    export_dwg: bool = False
    export_progress_xlsx: bool = True

    sw_execution_mode: str = ""
    sw_preferred_version: str = "auto"
    sw_connect_on_startup: bool = False
    sw_remote_url: str = ""
    sw_remote_token: str = ""
    sw_remote_timeout_sec: int = 600
    sw_headless_mode: bool = False
    sw_launch_policy: str = "attach_or_spawn"
    sw_hide_documents: bool = True
    sw_suppress_dialogs: bool = True
    sw_export_previews_in_headless: bool = True
    sw_close_on_exit: bool = False
    sw_parallel_workers: int = 1
    sw_aux_recycle_every: int = 40
    sw_prefetch_custom_scripts: bool = True
    sw_task_timeout_sec: int = 240
    auto_skip_non_part_by_filename: bool = True

    part_template: str = field(
        default_factory=lambda: _default_template_path("part", DEFAULT_PART_TEMPLATE)
    )
    drawing_a3_template: str = field(
        default_factory=lambda: _default_template_path("a3", DEFAULT_DRAWING_A3_TEMPLATE)
    )
    drawing_a4_template: str = field(
        default_factory=lambda: _default_template_path("a4", DEFAULT_DRAWING_A4_TEMPLATE)
    )
    machine_model_default: str = "DEMO-100"
    last_import_dir: str = str(Path.home() / "Documents")

    active_package_path: str = ""
    max_db_backups: int = 10
    standalone_output_dir: str = ""
    standalone_use_type_subfolders: bool = True
    standalone_parts_output_dir: str = ""
    standalone_drawings_output_dir: str = ""
    show_startup_wizard: bool = True
    show_project_panel: bool = True
    recent_packages: List[str] = field(default_factory=list)
    open_project_tabs: List[str] = field(default_factory=list)
    active_project_tab_index: int = 0

    def __post_init__(self) -> None:
        self.sw_remote_url = str(self.sw_remote_url or "").strip().rstrip("/")
        if self.sw_execution_mode not in SW_EXECUTION_MODES:
            self.sw_execution_mode = default_sw_execution_mode(self.sw_remote_url)
        pref_ver = str(self.sw_preferred_version or "").strip().lower()
        self.sw_preferred_version = pref_ver if pref_ver in SW_PREFERRED_VERSIONS else "auto"
        self.sw_connect_on_startup = bool(self.sw_connect_on_startup)
        self.sw_remote_token = str(self.sw_remote_token or "").strip()
        if self.sw_launch_policy not in SW_LAUNCH_POLICIES:
            self.sw_launch_policy = "attach_or_spawn"
        if self.output_layout_mode not in OUTPUT_LAYOUT_MODES:
            self.output_layout_mode = "centralized"
        self.active_package_path = str(self.active_package_path or "").strip()
        try:
            self.max_db_backups = max(1, int(self.max_db_backups))
        except (TypeError, ValueError):
            self.max_db_backups = 10

        self.show_startup_wizard = bool(self.show_startup_wizard)
        self.show_project_panel = bool(self.show_project_panel)
        if not isinstance(self.recent_packages, (list, tuple)):
            self.recent_packages = []
        else:
            normalized_recent: List[str] = []
            seen_recent: set[str] = set()
            for item in self.recent_packages:
                canon = canonicalize_path(item)  # type: ignore[arg-type]
                if not canon:
                    continue
                key = os.path.normcase(canon)
                if key in seen_recent:
                    continue
                seen_recent.add(key)
                normalized_recent.append(canon)
                if len(normalized_recent) >= 8:
                    break
            self.recent_packages = normalized_recent

        if not isinstance(self.open_project_tabs, (list, tuple)):
            self.open_project_tabs = []
        else:
            normalized_tabs: List[str] = []
            seen_tabs: set[str] = set()
            for item in self.open_project_tabs:
                canon = canonicalize_path(item)  # type: ignore[arg-type]
                if not canon:
                    continue
                key = os.path.normcase(canon)
                if key in seen_tabs:
                    continue
                seen_tabs.add(key)
                normalized_tabs.append(canon)
                if len(normalized_tabs) >= 16:
                    break
            self.open_project_tabs = normalized_tabs

        if isinstance(self.active_project_tab_index, bool):
            self.active_project_tab_index = 0
        else:
            try:
                self.active_project_tab_index = max(0, int(self.active_project_tab_index))
            except (TypeError, ValueError, OverflowError):
                self.active_project_tab_index = 0

        def _clamp_int(val: object, lo: int, hi: int, default: int) -> int:
            if isinstance(val, bool):
                return default
            try:
                parsed = int(val)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return default
            return max(lo, min(hi, parsed))

        self.auto_spec_self_check_retries = _clamp_int(self.auto_spec_self_check_retries, 0, 2, 1)
        self.auto_qa_repair_rounds = _clamp_int(self.auto_qa_repair_rounds, 0, 3, 2)
        self.qa_pass_score_threshold = _clamp_int(self.qa_pass_score_threshold, 50, 100, 85)
        if self.qa_acceptance_mode not in QA_ACCEPTANCE_MODES:
            self.qa_acceptance_mode = "3d_and_2d"
        self.auto_escalate_stubborn_rework = bool(self.auto_escalate_stubborn_rework)

        def _clamp_strict_int(val: object, lo: int, hi: int, default: int) -> int:
            if isinstance(val, (bool, float)):
                return default
            try:
                parsed = int(val)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return default
            return max(lo, min(hi, parsed))

        self.sw_parallel_workers = _clamp_strict_int(self.sw_parallel_workers, 1, 4, 1)
        self.sw_aux_recycle_every = _clamp_strict_int(self.sw_aux_recycle_every, 0, 500, 40)
        self.sw_remote_timeout_sec = _clamp_strict_int(self.sw_remote_timeout_sec, 30, 3600, 600)

        def _normalize_sw_task_timeout(val: object, default: int = 240) -> int:
            if isinstance(val, (bool, float)):
                return default
            try:
                parsed = int(val)  # type: ignore[arg-type]
            except (TypeError, ValueError, OverflowError):
                return default
            if parsed <= 0:
                return 0
            return max(60, min(1800, parsed))

        self.sw_task_timeout_sec = _normalize_sw_task_timeout(self.sw_task_timeout_sec, 240)
        self.auto_skip_non_part_by_filename = bool(self.auto_skip_non_part_by_filename)
        self.include_prerelease_updates = bool(self.include_prerelease_updates)
        self.agy_model = normalize_model_setting(self.agy_model)
        self.agy_script_model = normalize_model_setting(self.agy_script_model)
        self.codex_model = normalize_model_setting(self.codex_model)
        self.codex_script_model = normalize_model_setting(self.codex_script_model)
        self.openai_model = normalize_model_setting(self.openai_model)
        self.openai_script_model = normalize_model_setting(self.openai_script_model)
        self.gemini_model = normalize_model_setting(self.gemini_model)

    def record_recent_package(self, pkg_path: str | Path, max_items: int = 8) -> None:
        """Record a project package path at the top of recent_packages, deduplicated and capped."""
        canon = canonicalize_path(pkg_path)
        if not canon:
            return
        limit = max(1, int(max_items))
        new_key = os.path.normcase(canon)
        updated: List[str] = [canon]
        seen: set[str] = {new_key}
        for existing in self.recent_packages:
            existing_canon = canonicalize_path(existing)
            if not existing_canon:
                continue
            key = os.path.normcase(existing_canon)
            if key in seen:
                continue
            seen.add(key)
            updated.append(existing_canon)
            if len(updated) >= limit:
                break
        self.recent_packages = updated[:limit]

    def resolve_parts_dir(self) -> Path:
        if self.parts_output_dir.strip():
            return Path(self.parts_output_dir.strip())
        base = Path(self.output_dir)
        return (base / "01_零件_Parts") if self.use_type_subfolders else base

    def resolve_drawings_dir(self) -> Path:
        if self.drawings_output_dir.strip():
            return Path(self.drawings_output_dir.strip())
        base = Path(self.output_dir)
        return (base / "03_工程图_Drawings") if self.use_type_subfolders else base

    def export_summary_text(self) -> str:
        types = []
        if self.export_sldprt or self.export_slddrw:
            types.append("SLDPRT")
        if self.export_step:
            types.append("STEP")
        if self.export_slddrw:
            types.append("SLDDRW")
        if self.export_pdf:
            types.append("PDF")
        if self.export_dwg:
            types.append("DWG")
        return "+".join(types) if types else "仅预览"

    def resolve_agy_model(self, *, for_script: bool = False) -> str:
        """Resolve effective Antigravity CLI model; never falls back to empty CLI default."""
        if for_script and (self.agy_script_model or "").strip():
            return self.agy_script_model.strip()
        if (self.agy_model or "").strip():
            return self.agy_model.strip()
        return DEFAULT_AGY_MODEL

    def resolve_api_key(self) -> str:
        return (
            self.gemini_api_key.strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )

    def resolve_openai_api_key(self) -> str:
        return self.openai_api_key.strip() or os.environ.get("OPENAI_API_KEY", "").strip()

    def resolve_sw_remote_url(self) -> str:
        raw = str(self.sw_remote_url or "").strip().rstrip("/")
        if not raw:
            return ""
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"无效的远程 SW 建模机地址（仅支持 http:// 或 https:// 且须包含主机名）：{raw}")
        if any(ch in raw for ch in ("\r", "\n", "\x00", " ", "\t")):
            raise ValueError(f"远程 SW 建模机地址包含非法空白或控制字符：{raw}")
        _ = parsed.port
        return raw

    def resolve_openai_base_url(self) -> str:
        raw = (self.openai_base_url or "").strip().rstrip("/")
        if not raw:
            return "https://api.openai.com/v1"
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"无效的 OpenAI Base URL（仅支持 http:// 或 https:// 且须包含主机名）：{raw}")
        # Accessing `.port` validates any explicit port number (raises ValueError on invalid port).
        _ = parsed.port
        return raw

    def is_local_openai_base_url(self) -> bool:
        try:
            resolved = self.resolve_openai_base_url()
        except ValueError:
            return False
        host = (urllib.parse.urlsplit(resolved).hostname or "").strip().lower()
        return host in {"localhost", "127.0.0.1", "::1"}

    def heal_missing_templates(
        self,
        preferred_year: Optional[int] = None,
        program_data_dir: Optional[Path] = None,
    ) -> bool:
        """Replace missing standard SolidWorks template paths with detected local ones."""
        role_attrs = (
            ("part", "part_template"),
            ("a3", "drawing_a3_template"),
            ("a4", "drawing_a4_template"),
        )
        candidates = [
            (role, attr, getattr(self, attr))
            for role, attr in role_attrs
            if not (getattr(self, attr) and Path(getattr(self, attr)).is_file())
            and is_standard_sw_template_path(getattr(self, attr))
        ]
        if not candidates:
            return False

        detected = detect_solidworks_templates(
            preferred_year=preferred_year,
            program_data_dir=program_data_dir,
        )
        changed = False
        for role, attr, current in candidates:
            replacement = detected.get(role, "")
            if replacement and replacement != current and Path(replacement).is_file():
                setattr(self, attr, replacement)
                changed = True
        return changed

    @classmethod
    def load(cls) -> "AppConfig":
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
                cfg = cls(**valid)
                cfg.heal_missing_templates()
                return cfg
            except Exception:
                pass
        cfg = cls()
        cfg.heal_missing_templates()
        return cfg

    def save(self) -> None:
        atomic_write_text(
            CONFIG_PATH,
            json.dumps(asdict(self), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def save_preserving_shell_session(self) -> None:
        """Persist this config without clobbering sibling tabs' shell session state on disk."""
        payload = asdict(self)
        if CONFIG_PATH.exists():
            try:
                disk = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    if isinstance(disk.get("open_project_tabs"), list):
                        payload["open_project_tabs"] = list(disk["open_project_tabs"])
                    if isinstance(disk.get("active_project_tab_index"), int) and not isinstance(
                        disk.get("active_project_tab_index"), bool
                    ):
                        payload["active_project_tab_index"] = max(0, int(disk["active_project_tab_index"]))
                    disk_recent = disk.get("recent_packages")
                    if isinstance(disk_recent, list):
                        merged_recent: List[str] = []
                        seen: set[str] = set()
                        for raw in list(payload.get("recent_packages") or []) + disk_recent:
                            canon = canonicalize_path(raw)  # type: ignore[arg-type]
                            if not canon:
                                continue
                            key = os.path.normcase(canon)
                            if key in seen:
                                continue
                            seen.add(key)
                            merged_recent.append(canon)
                            if len(merged_recent) >= 8:
                                break
                        payload["recent_packages"] = merged_recent
            except (OSError, ValueError, TypeError):
                pass
        atomic_write_text(
            CONFIG_PATH,
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
