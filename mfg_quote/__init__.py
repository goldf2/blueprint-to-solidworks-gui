"""Manufacturing process planning, cost quoting, and production scheduling workbench."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sys
from typing import Dict, Mapping, Optional

__version__ = "2.5.0"


@dataclass(frozen=True)
class RuntimePaths:
    """Resolved runtime root, resource, config, and asset directories for source & frozen builds."""

    is_frozen: bool
    app_root: Path
    resource_root: Path
    project_root: Path
    config_dir: Path
    assets_dir: Path
    equipment_assets_dir: Path


def resolve_runtime_paths(
    *,
    frozen: Optional[bool] = None,
    executable: Optional[str | Path] = None,
    meipass: Optional[str | Path] = None,
    module_file: Optional[Path] = None,
) -> RuntimePaths:
    """Compute runtime roots for both source checkout and PyInstaller frozen executables."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if is_frozen:
        exe_path = Path(sys.executable if executable is None else executable).resolve()
        app_root = exe_path.parent
        raw_meipass = getattr(sys, "_MEIPASS", None) if meipass is None else meipass
        resource_root = Path(raw_meipass).resolve() if raw_meipass else app_root
    else:
        src_file = Path(__file__ if module_file is None else module_file).resolve()
        app_root = src_file.parent.parent
        resource_root = app_root

    project_root = app_root
    config_dir = app_root / "config"
    res_assets = resource_root / "assets"
    assets_dir = res_assets if res_assets.exists() else (app_root / "assets")
    equipment_assets_dir = assets_dir / "equipment"
    return RuntimePaths(
        is_frozen=is_frozen,
        app_root=app_root,
        resource_root=resource_root,
        project_root=project_root,
        config_dir=config_dir,
        assets_dir=assets_dir,
        equipment_assets_dir=equipment_assets_dir,
    )


_RUNTIME_PATHS = resolve_runtime_paths()

IS_FROZEN: bool = _RUNTIME_PATHS.is_frozen
APP_ROOT: Path = _RUNTIME_PATHS.app_root
RESOURCE_ROOT: Path = _RUNTIME_PATHS.resource_root
PROJECT_ROOT: Path = _RUNTIME_PATHS.project_root
CONFIG_DIR: Path = _RUNTIME_PATHS.config_dir
ASSETS_DIR: Path = _RUNTIME_PATHS.assets_dir
EQUIPMENT_ASSETS_DIR: Path = _RUNTIME_PATHS.equipment_assets_dir


def resource_path(
    rel: str | Path,
    *,
    resource_root: Optional[Path] = None,
    app_root: Optional[Path] = None,
) -> Path:
    """Resolve a relative bundled asset path safely across RESOURCE_ROOT (then APP_ROOT)."""
    raw = str(rel).strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"Invalid empty or NUL resource path: {rel!r}")
    if raw.startswith(("\\\\", "//", "\\/", "/\\")):
        raise ValueError(f"Unsafe network/UNC resource path: {rel!r}")

    rel_path = Path(raw)
    if rel_path.is_absolute() or rel_path.drive or rel_path.root or ".." in rel_path.parts:
        raise ValueError(f"Unsafe or non-relative resource path: {rel!r}")

    res_root = (resource_root or RESOURCE_ROOT).resolve()
    cand_res = (res_root / rel_path).resolve()
    if not cand_res.is_relative_to(res_root):
        raise ValueError(f"Resource path escapes resource root: {rel!r}")
    if cand_res.exists():
        return cand_res

    app_r = (app_root or APP_ROOT).resolve()
    if app_r != res_root:
        cand_app = (app_r / rel_path).resolve()
        if not cand_app.is_relative_to(app_r):
            raise ValueError(f"Resource path escapes app root: {rel!r}")
        if cand_app.exists():
            return cand_app

    return cand_res


_DEFAULT_CONFIG_FILES: tuple[str, ...] = (
    "equipment_catalog.json",
    "material_catalog.json",
    "operation_presets.json",
    "shop_rates.json",
    "treatment_catalog.json",
)


def ensure_writable_config_dir(
    target_dir: Optional[Path] = None,
    *,
    resource_root: Optional[Path] = None,
    is_frozen: Optional[bool] = None,
) -> Path:
    """Ensure writable config dir exists and seed missing bundled JSONs in frozen builds without overwriting."""
    dest = Path(target_dir) if target_dir is not None else CONFIG_DIR
    dest.mkdir(parents=True, exist_ok=True)
    frozen = IS_FROZEN if is_frozen is None else bool(is_frozen)
    res_root = Path(resource_root) if resource_root is not None else RESOURCE_ROOT
    if frozen:
        src_cfg = res_root / "config"
        if src_cfg.is_dir():
            try:
                same_dir = src_cfg.resolve() == dest.resolve()
            except OSError:
                same_dir = False
            if not same_dir:
                for fname in _DEFAULT_CONFIG_FILES:
                    src_file = src_cfg / fname
                    dst_file = dest / fname
                    if src_file.is_file() and not dst_file.exists():
                        shutil.copy2(src_file, dst_file)
    return dest


# Real Z25-20 project default paths (optionally overridable via MFG_QUOTE_* env vars)
_BUILTIN_Z25_BOM_XLSX = Path(
    r"C:\Users\goldf\Desktop\宇峰资料\板式送料机Z25-20\A4\Z25-20.xlsx"
)
_BUILTIN_Z25_SPECS_DIR = Path(
    r"C:\Users\goldf\Desktop\宇峰资料\板式送料机Z25-20_SolidWorks输出\00_图纸解析规格_Specs"
)
_BUILTIN_Z25_BLUEPRINTS_DIR = Path(
    r"C:\Users\goldf\.gemini\antigravity\brain\9e1c6b4b-050d-48cf-9a34-f5ce9bea38e1\scratch\blueprints"
)
_BUILTIN_Z25_EXPORT_DIR = Path(
    r"C:\Users\goldf\Desktop\宇峰资料\板式送料机Z25-20_SolidWorks输出\04_工艺文件与成本估算_Process_Cost"
)


def _env_path(env_var: str, default: Path, environ: Mapping[str, str]) -> Path:
    raw = str(environ.get(env_var, "")).strip()
    return Path(raw) if raw else default


def resolve_default_project_paths(
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Path]:
    """Resolve Z25-20 default project paths honoring optional MFG_QUOTE_* environment overrides."""
    env = os.environ if environ is None else environ
    return {
        "bom_xlsx": _env_path("MFG_QUOTE_BOM_XLSX", _BUILTIN_Z25_BOM_XLSX, env),
        "specs_dir": _env_path("MFG_QUOTE_SPECS_DIR", _BUILTIN_Z25_SPECS_DIR, env),
        "blueprints_dir": _env_path("MFG_QUOTE_BLUEPRINTS_DIR", _BUILTIN_Z25_BLUEPRINTS_DIR, env),
        "export_dir": _env_path("MFG_QUOTE_EXPORT_DIR", _BUILTIN_Z25_EXPORT_DIR, env),
    }


_DEFAULT_PROJECT_PATHS = resolve_default_project_paths()
DEFAULT_Z25_BOM_XLSX: Path = _DEFAULT_PROJECT_PATHS["bom_xlsx"]
DEFAULT_Z25_SPECS_DIR: Path = _DEFAULT_PROJECT_PATHS["specs_dir"]
DEFAULT_Z25_BLUEPRINTS_DIR: Path = _DEFAULT_PROJECT_PATHS["blueprints_dir"]
DEFAULT_Z25_EXPORT_DIR: Path = _DEFAULT_PROJECT_PATHS["export_dir"]

WORKCENTER_ORDER: tuple[str, ...] = (
    "下料切割",
    "车削",
    "铣削/CNC",
    "大型龙门镗铣",
    "钻攻插槽",
    "精密磨削",
    "铆焊",
    "装配调试",
)

SUBCONTRACT_WORKCENTERS: tuple[str, ...] = (
    "外协热处理",
    "外协表面处理",
)

ALL_STEP_WORKCENTERS: tuple[str, ...] = (
    *WORKCENTER_ORDER,
    *SUBCONTRACT_WORKCENTERS,
)

REVIEW_STATUS_OPTIONS: tuple[str, ...] = (
    "待复审",
    "已复审",
    "已调整",
    "存疑待核",
)
