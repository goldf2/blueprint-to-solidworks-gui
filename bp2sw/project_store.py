"""Two-mode project storage (Decorated .bp2sw Folder Package & .bp2sw_folder.json) and MD5 4-state reconciliation.

Headless core module with zero GUI toolkit dependencies.
"""

from __future__ import annotations

import ctypes
import datetime
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from pydantic import ValidationError

from .cad_ingest import ingest_source_file
from .config import atomic_write_text
from .excel_tracker import guess_drawing_no_from_filename, normalize_drawing_no
from .schemas import BlueprintSpec, TaskRecord, is_task_non_part, normalize_task_tags

logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 1
PACKAGE_EXT: str = ".bp2sw"
PROJECT_DB_NAME: str = ".bp2sw_project.db"
PROJECT_ICON_NAME: str = ".bp2sw_icon.ico"
DESKTOP_INI_NAME: str = "desktop.ini"
BACKUP_DIR_NAME: str = ".bp2sw_backups"

SOURCES_DIR_NAME: str = "00_原始图纸_Sources"
SPECS_DIR_NAME: str = "00_图纸解析规格_Specs"
BOM_DIR_NAME: str = "00_BOM"
PARTS_DIR_NAME: str = "01_零件_Parts"
DRAWINGS_DIR_NAME: str = "03_工程图_Drawings"
COST_DIR_NAME: str = "04_工艺与报价_Cost"
EXCLUDED_DIR_NAME: str = "98_非零件与屏蔽图纸_Excluded"
EXCLUDED_SOURCES_SUBDIR: str = "00_原始图纸_Sources"
EXCLUDED_ARTIFACTS_SUBDIR: str = "01_已停用模型与工程图_Artifacts"
EXCLUDED_MANIFEST_NAME: str = "excluded_manifest.json"
QUARANTINE_DIR_NAME: str = "99_重复隔离区_Quarantine"
TRASH_DIR_NAME: str = "99_回收站_Trash"

STANDARD_PACKAGE_SUBDIRS: Tuple[str, ...] = (
    SOURCES_DIR_NAME,
    SPECS_DIR_NAME,
    BOM_DIR_NAME,
    PARTS_DIR_NAME,
    DRAWINGS_DIR_NAME,
    COST_DIR_NAME,
)

FOLDER_MANIFEST_NAME: str = ".bp2sw_folder.json"
FOLDER_MANIFEST_SCHEMA_VERSION: str = "1.0"

REQUIRED_TABLES: FrozenSet[str] = frozenset(
    {
        "project_meta",
        "drawings",
        "folder_snapshots",
    }
)

REQUIRED_TABLE_COLUMNS: Dict[str, FrozenSet[str]] = {
    "project_meta": frozenset({"key", "value"}),
    "drawings": frozenset(
        {
            "task_id",
            "position",
            "drawing_number",
            "part_name",
            "material",
            "source_group",
            "original_filename",
            "source_rel_path",
            "image_rel_path",
            "dxf_rel_path",
            "spec_rel_path",
            "part_rel_path",
            "step_rel_path",
            "drawing_rel_path",
            "pdf_rel_path",
            "dwg_rel_path",
            "preview_3d_rel_path",
            "preview_drw_rel_path",
            "file_md5",
            "file_size",
            "mtime_ns",
            "md5_state",
            "previous_md5",
            "previous_spec_json",
            "previous_custom_script",
            "record_json",
            "updated_at",
        }
    ),
    "folder_snapshots": frozenset(
        {
            "folder_key",
            "folder_path",
            "bom_path",
            "files_json",
            "updated_at",
        }
    ),
}

_REL_COL_ALLOWED_SUBDIRS: Dict[str, Tuple[str, ...]] = {
    "source_rel_path": (SOURCES_DIR_NAME, EXCLUDED_DIR_NAME),
    "image_rel_path": (SOURCES_DIR_NAME, "_cad_cache", EXCLUDED_DIR_NAME),
    "dxf_rel_path": (SOURCES_DIR_NAME, "_cad_cache", EXCLUDED_DIR_NAME),
    "spec_rel_path": (SPECS_DIR_NAME,),
    "bom_rel_path": (BOM_DIR_NAME,),
    "part_rel_path": (PARTS_DIR_NAME, EXCLUDED_DIR_NAME),
    "step_rel_path": (PARTS_DIR_NAME, EXCLUDED_DIR_NAME),
    "drawing_rel_path": (DRAWINGS_DIR_NAME, EXCLUDED_DIR_NAME),
    "pdf_rel_path": (DRAWINGS_DIR_NAME, EXCLUDED_DIR_NAME),
    "dwg_rel_path": (DRAWINGS_DIR_NAME, EXCLUDED_DIR_NAME),
    "preview_3d_rel_path": ("_previews",),
    "preview_drw_rel_path": ("_previews",),
}

_EXCLUDED_COL_REQUIRED_SUBDIR: Dict[str, str] = {
    "source_rel_path": EXCLUDED_SOURCES_SUBDIR,
    "image_rel_path": EXCLUDED_SOURCES_SUBDIR,
    "dxf_rel_path": EXCLUDED_SOURCES_SUBDIR,
    "part_rel_path": EXCLUDED_ARTIFACTS_SUBDIR,
    "step_rel_path": EXCLUDED_ARTIFACTS_SUBDIR,
    "drawing_rel_path": EXCLUDED_ARTIFACTS_SUBDIR,
    "pdf_rel_path": EXCLUDED_ARTIFACTS_SUBDIR,
    "dwg_rel_path": EXCLUDED_ARTIFACTS_SUBDIR,
}

_EXCLUDED_SOURCE_ATTRS: Tuple[str, ...] = ("source_path", "image_path", "dxf_path")
_EXCLUDED_ARTIFACT_ATTRS: Tuple[str, ...] = (
    "part_path",
    "step_path",
    "drawing_path",
    "pdf_path",
    "dwg_path",
)
_ALLOWED_EXCLUDED_RESTORE_ATTRS: FrozenSet[str] = frozenset(
    (*_EXCLUDED_SOURCE_ATTRS, *_EXCLUDED_ARTIFACT_ATTRS)
)
_ALL_TASK_PATH_ATTRS: Tuple[str, ...] = (
    "source_path",
    "image_path",
    "dxf_path",
    "part_crop_path",
    "part_path",
    "step_path",
    "drawing_path",
    "pdf_path",
    "dwg_path",
    "preview_3d_path",
    "preview_drw_path",
)

_FORBIDDEN_INTERNAL_FILENAMES: FrozenSet[str] = frozenset(
    {
        DESKTOP_INI_NAME.lower(),
        PROJECT_ICON_NAME.lower(),
        PROJECT_DB_NAME.lower(),
        f"{PROJECT_DB_NAME}-wal".lower(),
        f"{PROJECT_DB_NAME}-shm".lower(),
        f"{PROJECT_DB_NAME}-journal".lower(),
        FOLDER_MANIFEST_NAME.lower(),
        EXCLUDED_MANIFEST_NAME.lower(),
    }
)

INTERNAL_CACHE_DIR_NAMES: FrozenSet[str] = frozenset(
    {
        "_db_cache",
        "_cad_cache",
        "_previews",
        "_antigravity_bridge",
        ".bp2sw_backups",
        EXCLUDED_DIR_NAME.lower(),
        QUARANTINE_DIR_NAME.lower(),
        "_重复隔离区_quarantine",
        TRASH_DIR_NAME.lower(),
        "_回收站_trash",
    }
)

MD5_CHUNK_SIZE: int = 1024 * 1024  # 1 MiB streaming buffer
SQLITE_MAGIC_HEADER: bytes = b"SQLite format 3\x00"

_FILE_ATTRIBUTE_READONLY: int = 0x1
_FILE_ATTRIBUTE_HIDDEN: int = 0x2
_FILE_ATTRIBUTE_SYSTEM: int = 0x4
_FILE_ATTRIBUTE_NORMAL: int = 0x80
_INVALID_FILE_ATTRIBUTES: int = 0xFFFFFFFF

_WINDOWS_RESERVED_NAMES: FrozenSet[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


class ProjectStoreError(RuntimeError):
    """Raised when project package validation, backup, restore, or merge fails closed."""


@dataclass
class BackupInfo:
    path: Path
    filename: str
    size_bytes: int
    created_at: str


@dataclass
class MergeReport:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    files_copied: int = 0
    backup_path: Optional[Path] = None


@dataclass
class ReconcileExactHit:
    task_id: str
    drawing_number: str
    filename: str
    file_md5: str
    source_origin: str


@dataclass
class ReconcileModifiedItem:
    task_id: str
    drawing_number: str
    filename: str
    old_md5: str
    new_md5: str
    match_reason: str


@dataclass
class ReconcileMissingItem:
    folder: str
    filename: str
    drawing_number: str = ""
    part_name: str = ""
    file_md5: str = ""


@dataclass
class ReconcileMovedItem:
    old_folder: str
    old_filename: str
    new_path: str
    drawing_number: str = ""
    file_md5: str = ""


@dataclass
class ReconcileNewItem:
    task_id: str
    drawing_number: str
    filename: str
    file_md5: str


@dataclass
class ReconciliationReport:
    exact_hits: List[ReconcileExactHit] = field(default_factory=list)
    modified_files: List[ReconcileModifiedItem] = field(default_factory=list)
    missing_files: List[ReconcileMissingItem] = field(default_factory=list)
    moved_files: List[ReconcileMovedItem] = field(default_factory=list)
    new_files: List[ReconcileNewItem] = field(default_factory=list)

    def summary_line(self) -> str:
        missing_or_moved = len(self.missing_files) + len(self.moved_files)
        return (
            f"命中MD5缓存 {len(self.exact_hits)} 张 | "
            f"图纸变动 {len(self.modified_files)} 张 | "
            f"新增 {len(self.new_files)} 张 | "
            f"缺失/迁移 {missing_or_moved} 张"
        )

    def has_findings(self) -> bool:
        return bool(
            self.exact_hits
            or self.modified_files
            or self.missing_files
            or self.moved_files
            or self.new_files
        )


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _norm_path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def compute_file_md5(path: Path | str) -> Tuple[str, int, int]:
    """Compute lowercase 32-hex MD5 using 1 MiB streaming reads; return (md5, size, mtime_ns)."""
    p = Path(path)
    hasher = hashlib.md5()
    with open(p, "rb") as fh:
        st = os.fstat(fh.fileno())
        while True:
            chunk = fh.read(MD5_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower(), int(st.st_size), int(st.st_mtime_ns)


def sanitize_filename(name: str, fallback: str = "file", fallback_ext: str = "") -> str:
    """Sanitize a filename safely for Windows/POSIX filesystems without path traversal."""
    raw = str(name or "").replace("\\", "/")
    raw = raw.rsplit("/", 1)[-1]
    raw = _DRIVE_PREFIX_RE.sub("", raw)
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw).strip().strip(".")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback

    stem, ext = os.path.splitext(cleaned)
    stem = stem.strip().rstrip(". ")
    if not stem or stem in (".", ".."):
        stem = fallback
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"

    if not ext and fallback_ext:
        ext = fallback_ext if fallback_ext.startswith(".") else f".{fallback_ext}"
    ext = _UNSAFE_FILENAME_RE.sub("", ext)

    max_stem_len = max(16, 120 - len(ext))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(". ") or fallback
    return f"{stem}{ext}"


def sanitize_spec_stem(label: str, fallback: str = "spec") -> str:
    """Sanitize a drawing number or label into a safe filename stem (preserving '/' as '_')."""
    raw = _DRIVE_PREFIX_RE.sub("", str(label or "").strip())
    raw = raw.replace("\\", "_").replace("/", "_")
    while ".." in raw:
        raw = raw.replace("..", "_")
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 100:
        cleaned = cleaned[:100].rstrip(" ._") or fallback
    return cleaned


def sanitize_rel_subpath(subpath: str) -> Path:
    """Convert an arbitrary group/subpath into a safe relative Path that cannot escape root."""
    if not subpath:
        return Path()
    raw = _DRIVE_PREFIX_RE.sub("", str(subpath).replace("\\", "/"))
    parts: List[str] = []
    for seg in raw.split("/"):
        s = seg.strip()
        if not s or s in (".", ".."):
            continue
        safe_seg = sanitize_filename(s, fallback="group")
        if safe_seg and safe_seg not in (".", ".."):
            parts.append(safe_seg)
    return Path(*parts) if parts else Path()


def ensure_package_dir_name(name: str) -> str:
    """Sanitize an equipment package name and ensure it ends with `.bp2sw`."""
    raw = str(name or "").strip()
    if raw.lower().endswith(PACKAGE_EXT):
        raw = raw[: -len(PACKAGE_EXT)]
    safe = sanitize_filename(raw, fallback="EquipmentProject")
    if safe.lower().endswith(PACKAGE_EXT):
        return safe
    return f"{safe}{PACKAGE_EXT}"


def _package_stem(pkg_root: Path) -> str:
    name = pkg_root.name
    if name.lower().endswith(PACKAGE_EXT):
        stem = name[: -len(PACKAGE_EXT)]
    else:
        stem = pkg_root.stem
    return sanitize_filename(stem, fallback="project")


def _is_link_or_reparse_point(path: Path | str) -> bool:
    """Return True if `path` is a symlink, Windows junction/reparse point, or fails lstat unexpectedly."""
    try:
        is_junc = getattr(os.path, "isjunction", None)
        if callable(is_junc) and is_junc(path):
            return True
    except OSError:
        return True
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(st, "st_file_attributes", 0) & reparse_flag:
        return True
    return False


def _safe_target_in_dir(base_dir: Path, rel_path: Path | str) -> Path:
    """Resolve `base_dir / rel_path` and verify strict containment inside `base_dir`."""
    base = base_dir.resolve()
    rel = Path(rel_path)
    if rel.is_absolute() or bool(rel.drive):
        raise ProjectStoreError(f"拒绝使用绝对路径写出到项目目录之外：{rel_path}")
    target = (base / rel).resolve()
    if not target.is_relative_to(base) or target == base:
        raise ProjectStoreError(f"非法相对路径，拒绝越界访问：{rel_path}")
    return target


def _validate_rel_path_for_column(base_root: Path, rel_path: str, col_name: str) -> Tuple[Path, str]:
    """Validate that `rel_path` resolves strictly inside an allowed package subdirectory for `col_name`."""
    raw = str(rel_path or "").strip()
    if not raw:
        raise ProjectStoreError(f"相对路径为空 ({col_name})")
    normalized = raw.replace("\\", "/")
    if _DRIVE_PREFIX_RE.match(normalized):
        raise ProjectStoreError(f"拒绝含盘符的非法相对路径 ({col_name})：{raw}")
    rel_obj = Path(normalized)
    if rel_obj.is_absolute() or bool(rel_obj.drive) or ".." in rel_obj.parts:
        raise ProjectStoreError(f"拒绝绝对路径或目录穿越 ({col_name})：{raw}")

    allowed_dirs = _REL_COL_ALLOWED_SUBDIRS.get(col_name)
    if not allowed_dirs:
        raise ProjectStoreError(f"未知的相对路径列：{col_name}")

    base = base_root.resolve()
    resolved = (base / rel_obj).resolve()
    if not resolved.is_relative_to(base) or resolved == base:
        raise ProjectStoreError(f"路径越界拒绝访问 ({col_name})：{raw}")

    rel_parts = resolved.relative_to(base).parts
    if len(rel_parts) < 2:
        raise ProjectStoreError(f"拒绝访问项目包根目录文件 ({col_name})：{raw}")

    allowed_lower = {d.lower() for d in allowed_dirs}
    if rel_parts[0].lower() not in allowed_lower:
        raise ProjectStoreError(
            f"路径 {raw} 不在列 {col_name} 允许的子目录范围内 ({', '.join(allowed_dirs)})"
        )
    if rel_parts[0].lower() == EXCLUDED_DIR_NAME.lower():
        expected_sub = _EXCLUDED_COL_REQUIRED_SUBDIR.get(col_name)
        if not expected_sub or len(rel_parts) < 3 or rel_parts[1].lower() != expected_sub.lower():
            raise ProjectStoreError(
                f"路径 {raw} 不在屏蔽目录允许的子目录范围内 ({col_name})"
            )

    if any(part.lower() in _FORBIDDEN_INTERNAL_FILENAMES for part in rel_parts):
        raise ProjectStoreError(f"拒绝读写项目包内部受保护文件 ({col_name})：{raw}")
    if any(part.lower() == BACKUP_DIR_NAME.lower() for part in rel_parts):
        raise ProjectStoreError(f"拒绝通过资源列访问备份目录 ({col_name})：{raw}")

    return resolved, resolved.relative_to(base).as_posix()


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Atomically copy `src` to `dst` via a same-directory temp file + os.replace."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(src, "rb") as rfh, open(tmp_path, "wb") as wfh:
            shutil.copyfileobj(rfh, wfh, length=MD5_CHUNK_SIZE)
            wfh.flush()
        os.replace(tmp_path, dst)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _clear_win_hidden_system_ro(path: Path) -> None:
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return
    try:
        ctypes.windll.kernel32.SetFileAttributesW(str(path), _FILE_ATTRIBUTE_NORMAL)
    except Exception:
        pass


def _set_win_attributes(path: Path, attrs: int) -> None:
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return
    try:
        ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs)
    except Exception:
        pass


def _add_win_dir_readonly(path: Path) -> None:
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return
    try:
        k32 = ctypes.windll.kernel32
        cur = int(k32.GetFileAttributesW(str(path)))
        if cur == _INVALID_FILE_ATTRIBUTES:
            k32.SetFileAttributesW(str(path), _FILE_ATTRIBUTE_READONLY)
        else:
            k32.SetFileAttributesW(str(path), cur | _FILE_ATTRIBUTE_READONLY)
    except Exception:
        pass


def find_default_icon_path() -> Optional[Path]:
    """Locate bundled `assets/app_icon.ico` across source tree and PyInstaller frozen builds."""
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / "app_icon.ico")
    candidates.append(Path(__file__).resolve().parent.parent / "assets" / "app_icon.ico")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def decorate_project_folder(
    pkg_root: Path | str,
    icon_source_path: Optional[Path | str] = None,
) -> bool:
    """Decorate a `.bp2sw` folder with `.bp2sw_icon.ico` + `desktop.ini` + Explorer attributes."""
    root = Path(pkg_root).resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
        icon_src: Optional[Path] = None
        if icon_source_path:
            cand = Path(icon_source_path)
            if cand.is_file():
                icon_src = cand
        if icon_src is None:
            icon_src = find_default_icon_path()

        dst_icon = root / PROJECT_ICON_NAME
        if icon_src is not None:
            if dst_icon.exists():
                _clear_win_hidden_system_ro(dst_icon)
            if icon_src.resolve() != dst_icon.resolve():
                shutil.copy2(icon_src, dst_icon)
            _set_win_attributes(dst_icon, _FILE_ATTRIBUTE_HIDDEN | _FILE_ATTRIBUTE_SYSTEM)

        ini_path = root / DESKTOP_INI_NAME
        if ini_path.exists():
            _clear_win_hidden_system_ro(ini_path)
        ini_text = (
            "[.ShellClassInfo]\r\n"
            f"IconResource={PROJECT_ICON_NAME},0\r\n"
            "InfoTip=Blueprint-to-SolidWorks Project Package\r\n"
        )
        ini_path.write_bytes(ini_text.encode("utf-16"))
        _set_win_attributes(ini_path, _FILE_ATTRIBUTE_HIDDEN | _FILE_ATTRIBUTE_SYSTEM)
        _add_win_dir_readonly(root)
        return True
    except OSError as exc:
        logger.warning("项目包图标装饰失败 (%s): %s", root, exc)
        return False


def validate_project_db_file(db_path: Path | str) -> Dict[str, str]:
    """Validate SQLite header, PRAGMA integrity_check, required tables, and schema_version."""
    p = Path(db_path)
    if not p.is_file():
        raise ProjectStoreError(f"项目数据库文件不存在：{p}")
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise ProjectStoreError(f"无法访问项目数据库文件 ({p.name})：{exc}") from exc
    if size < len(SQLITE_MAGIC_HEADER):
        raise ProjectStoreError(f"项目数据库文件已损坏或为空：{p.name}")
    try:
        with open(p, "rb") as fh:
            header = fh.read(len(SQLITE_MAGIC_HEADER))
    except OSError as exc:
        raise ProjectStoreError(f"无法读取项目数据库文件 ({p.name})：{exc}") from exc
    if header != SQLITE_MAGIC_HEADER:
        raise ProjectStoreError(f"文件不是有效的 SQLite 项目数据库：{p.name}")

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(p), timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        check_rows = conn.execute("PRAGMA integrity_check").fetchall()
        if len(check_rows) != 1 or str(check_rows[0][0]).strip().lower() != "ok":
            detail = "; ".join(str(r[0]) for r in check_rows[:3])
            raise ProjectStoreError(f"项目数据库完整性校验失败 ({p.name})：{detail}")

        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = REQUIRED_TABLES - tables
        if missing:
            raise ProjectStoreError(
                f"项目数据库缺少必要表结构 ({p.name})：{', '.join(sorted(missing))}"
            )

        for tbl_name, required_cols in REQUIRED_TABLE_COLUMNS.items():
            actual_cols = {
                str(r[1])
                for r in conn.execute(f"PRAGMA table_info({tbl_name})").fetchall()
            }
            missing_cols = required_cols - actual_cols
            if missing_cols:
                raise ProjectStoreError(
                    f"项目数据库表 {tbl_name} 缺少必要字段 ({p.name})：{', '.join(sorted(missing_cols))}"
                )

        meta: Dict[str, str] = {
            str(k): str(v)
            for k, v in conn.execute("SELECT key, value FROM project_meta").fetchall()
        }
        raw_ver = meta.get("schema_version", "").strip()
        try:
            ver = int(raw_ver)
        except ValueError as exc:
            raise ProjectStoreError(
                f"项目数据库缺少或包含无效的 schema_version ({raw_ver!r})：{p.name}"
            ) from exc
        if ver < 1 or ver > SCHEMA_VERSION:
            raise ProjectStoreError(
                f"不支持的项目数据库版本 v{ver}（当前支持 v1..v{SCHEMA_VERSION}）：{p.name}"
            )
        return meta
    except ProjectStoreError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise ProjectStoreError(f"项目数据库校验失败 ({p.name})：{exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def is_project_package_dir(path: Path | str) -> bool:
    """Return True if `path` is a directory containing `.bp2sw_project.db`."""
    p = Path(path)
    return p.is_dir() and (p / PROJECT_DB_NAME).is_file()


_TASK_REL_PATH_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("source_path", "source_rel_path"),
    ("image_path", "image_rel_path"),
    ("dxf_path", "dxf_rel_path"),
    ("part_path", "part_rel_path"),
    ("step_path", "step_rel_path"),
    ("drawing_path", "drawing_rel_path"),
    ("pdf_path", "pdf_rel_path"),
    ("dwg_path", "dwg_rel_path"),
    ("preview_3d_path", "preview_3d_rel_path"),
    ("preview_drw_path", "preview_drw_rel_path"),
)


class EquipmentProjectPackage:
    """Mode 1: Decorated Windows Folder Package (`<EquipmentName>.bp2sw\\`) with lightweight SQLite index."""

    def __init__(
        self,
        pkg_root: Path | str,
        *,
        create_if_missing: bool = True,
        auto_backup_on_open: bool = True,
        max_backups: int = 10,
        project_name: str = "",
        decorate: bool = True,
        icon_source_path: Optional[Path | str] = None,
    ) -> None:
        self.root: Path = Path(pkg_root).resolve()
        self._root_str: str = str(self.root)
        self._root_norm: str = os.path.normcase(self._root_str)
        self._root_prefix_norm: str = (
            self._root_norm if self._root_norm.endswith(os.sep) else self._root_norm + os.sep
        )
        self.max_backups: int = max(1, int(max_backups))
        self._lock = threading.RLock()
        self._file_io_lock = threading.Lock()
        self._closed: bool = False
        self.last_auto_backup_path: Optional[Path] = None
        # Incremental persistence caches (guarded by self._lock)
        # task_id -> (exact_spec_json, target_str, st_size, st_mtime_ns, rel_path)
        self._spec_file_cache: Dict[str, Tuple[str, str, int, int, str]] = {}
        # task_id -> (record_json, position, spec_rel_path, updated_at, original_filename)
        self._saved_row_cache: Dict[str, Tuple[str, int, str, str, str]] = {}
        self._saved_row_cache_ready: bool = False
        self._known_spec_rels: Set[str] = set()

        db_exists = self.db_path.exists()
        if not create_if_missing:
            if not self.root.is_dir():
                raise ProjectStoreError(f"项目包目录不存在：{self.root}")
            if not db_exists:
                raise ProjectStoreError(f"目录不是有效的设备项目包（缺少 {PROJECT_DB_NAME}）：{self.root}")
            validate_project_db_file(self.db_path)
        elif db_exists:
            validate_project_db_file(self.db_path)

        self.root.mkdir(parents=True, exist_ok=True)
        for sub in STANDARD_PACKAGE_SUBDIRS:
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        try:
            self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._apply_pragmas()
            self._init_schema(project_name=project_name or self.package_name)
        except ProjectStoreError:
            if getattr(self, "_conn", None) is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
            self._closed = True
            raise
        except (sqlite3.Error, OSError) as exc:
            if getattr(self, "_conn", None) is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
            self._closed = True
            raise ProjectStoreError(f"无法打开或初始化项目数据库 ({self.db_path.name})：{exc}") from exc

        if decorate:
            decorate_project_folder(self.root, icon_source_path=icon_source_path)

        if db_exists and auto_backup_on_open:
            self.last_auto_backup_path = self.create_backup(max_backups=self.max_backups)

    def __enter__(self) -> "EquipmentProjectPackage":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def db_path(self) -> Path:
        return self.root / PROJECT_DB_NAME

    @property
    def backup_dir(self) -> Path:
        return self.root / BACKUP_DIR_NAME

    @property
    def sources_dir(self) -> Path:
        return self.root / SOURCES_DIR_NAME

    @property
    def specs_dir(self) -> Path:
        return self.root / SPECS_DIR_NAME

    @property
    def bom_dir(self) -> Path:
        return self.root / BOM_DIR_NAME

    @property
    def parts_dir(self) -> Path:
        return self.root / PARTS_DIR_NAME

    @property
    def drawings_dir(self) -> Path:
        return self.root / DRAWINGS_DIR_NAME

    @property
    def cost_dir(self) -> Path:
        return self.root / COST_DIR_NAME

    @property
    def excluded_dir(self) -> Path:
        return self.root / EXCLUDED_DIR_NAME

    @property
    def excluded_sources_dir(self) -> Path:
        return self.excluded_dir / EXCLUDED_SOURCES_SUBDIR

    @property
    def excluded_artifacts_dir(self) -> Path:
        return self.excluded_dir / EXCLUDED_ARTIFACTS_SUBDIR

    @property
    def excluded_manifest_path(self) -> Path:
        return self.excluded_dir / EXCLUDED_MANIFEST_NAME

    @property
    def quarantine_dir(self) -> Path:
        return self.root / QUARANTINE_DIR_NAME

    @property
    def trash_dir(self) -> Path:
        return self.root / TRASH_DIR_NAME

    def is_package_mode(self) -> bool:
        """Return True when this store points to an open, valid `.bp2sw` package directory."""
        return bool(not self._closed and is_project_package_dir(self.root))

    @property
    def package_name(self) -> str:
        return _package_stem(self.root)

    def _ensure_open(self) -> None:
        if self._closed:
            raise ProjectStoreError("项目包数据库连接已关闭。")

    def _apply_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")

    def _init_schema(self, *, project_name: str) -> None:
        now = _now_iso()
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS project_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS drawings (
                    task_id TEXT PRIMARY KEY,
                    position INTEGER NOT NULL DEFAULT 0,
                    drawing_number TEXT DEFAULT '',
                    part_name TEXT DEFAULT '',
                    material TEXT DEFAULT '',
                    source_group TEXT DEFAULT '',
                    custom_group TEXT DEFAULT '',
                    tags TEXT DEFAULT '[]',
                    manual_non_part INTEGER DEFAULT 0,
                    original_filename TEXT DEFAULT '',
                    source_rel_path TEXT DEFAULT '',
                    image_rel_path TEXT DEFAULT '',
                    dxf_rel_path TEXT DEFAULT '',
                    spec_rel_path TEXT DEFAULT '',
                    part_rel_path TEXT DEFAULT '',
                    step_rel_path TEXT DEFAULT '',
                    drawing_rel_path TEXT DEFAULT '',
                    pdf_rel_path TEXT DEFAULT '',
                    dwg_rel_path TEXT DEFAULT '',
                    preview_3d_rel_path TEXT DEFAULT '',
                    preview_drw_rel_path TEXT DEFAULT '',
                    file_md5 TEXT DEFAULT '',
                    file_size INTEGER DEFAULT 0,
                    mtime_ns INTEGER DEFAULT 0,
                    md5_state TEXT DEFAULT '',
                    previous_md5 TEXT DEFAULT '',
                    previous_spec_json TEXT DEFAULT '',
                    previous_custom_script TEXT DEFAULT '',
                    record_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drawings_file_md5 ON drawings(file_md5);
                CREATE INDEX IF NOT EXISTS idx_drawings_position ON drawings(position);
                CREATE TABLE IF NOT EXISTS folder_snapshots (
                    folder_key TEXT PRIMARY KEY,
                    folder_path TEXT NOT NULL,
                    bom_path TEXT DEFAULT '',
                    files_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._migrate_drawings_columns()
            defaults = {
                "schema_version": str(SCHEMA_VERSION),
                "project_name": project_name,
                "machine_model": "",
                "bom_rel_path": "",
                "bom_md5": "",
                "created_at": now,
                "updated_at": now,
            }
            for k, v in defaults.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO project_meta(key, value) VALUES (?, ?)",
                    (k, v),
                )

    def _migrate_drawings_columns(self) -> None:
        """Idempotently add v1.3.0 document organization columns to existing v1.2.0 databases."""
        existing_cols = {
            str(r[1])
            for r in self._conn.execute("PRAGMA table_info(drawings)").fetchall()
        }
        migrations: Tuple[Tuple[str, str], ...] = (
            ("custom_group", "TEXT DEFAULT ''"),
            ("tags", "TEXT DEFAULT '[]'"),
            ("manual_non_part", "INTEGER DEFAULT 0"),
        )
        for col_name, col_ddl in migrations:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE drawings ADD COLUMN {col_name} {col_ddl}")

    def _invalidate_persistence_caches(self) -> None:
        self._spec_file_cache.clear()
        self._saved_row_cache.clear()
        self._saved_row_cache_ready = False
        self._known_spec_rels.clear()

    def close(self) -> None:
        with self._lock:
            self._invalidate_persistence_caches()
            if self._closed:
                return
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            try:
                self._conn.close()
            finally:
                self._closed = True

    # ------------------------------------------------------------------
    # Metadata & Relative Path Helpers
    # ------------------------------------------------------------------
    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            self._ensure_open()
            try:
                row = self._conn.execute(
                    "SELECT value FROM project_meta WHERE key = ?",
                    (key,),
                ).fetchone()
                return str(row["value"]) if row is not None else default
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取项目元数据失败 ({key})：{exc}") from exc

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._ensure_open()
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO project_meta(key, value) VALUES (?, ?)",
                        (key, str(value)),
                    )
                    self._conn.execute(
                        "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('updated_at', ?)",
                        (_now_iso(),),
                    )
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"写入项目元数据失败 ({key})：{exc}") from exc

    def get_all_meta(self) -> Dict[str, str]:
        with self._lock:
            self._ensure_open()
            try:
                return {
                    str(r["key"]): str(r["value"])
                    for r in self._conn.execute("SELECT key, value FROM project_meta").fetchall()
                }
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取项目元数据失败：{exc}") from exc

    def to_rel_path(self, path_str: str) -> str:
        """Convert a path inside `self.root` into a POSIX relative path, else return ''."""
        raw = str(path_str or "").strip()
        if not raw:
            return ""
        # Fast path for clean absolute paths inside self.root without '..', '~' (8.3 alias), or symlinks
        if ".." not in raw and "~" not in raw and os.path.isabs(raw):
            cleaned = os.path.normpath(raw)
            norm_cleaned = os.path.normcase(cleaned)
            if norm_cleaned == self._root_norm:
                return "."
            if norm_cleaned.startswith(self._root_prefix_norm):
                rel_part = cleaned[len(self._root_prefix_norm) :]
                if rel_part and not _is_link_or_reparse_point(cleaned):
                    cur_check = os.path.dirname(cleaned)
                    has_link = False
                    while cur_check and os.path.normcase(cur_check) != self._root_norm:
                        if _is_link_or_reparse_point(cur_check):
                            has_link = True
                            break
                        nxt = os.path.dirname(cur_check)
                        if nxt == cur_check:
                            has_link = True
                            break
                        cur_check = nxt
                    if not has_link:
                        return rel_part.replace("\\", "/")
        try:
            p = Path(raw).resolve()
            if p.is_relative_to(self.root):
                return p.relative_to(self.root).as_posix()
        except OSError:
            pass
        return ""

    def resolve_rel_path(self, rel_path: str) -> str:
        """Resolve a POSIX relative path inside `self.root`; fail closed on path traversal."""
        raw = str(rel_path or "").strip()
        if not raw:
            return ""
        rel = Path(raw)
        if rel.is_absolute():
            raise ProjectStoreError(f"数据库包含非法的绝对相对路径记录：{raw}")
        resolved = (self.root / rel).resolve()
        if not resolved.is_relative_to(self.root):
            raise ProjectStoreError(f"数据库包含越界相对路径记录：{raw}")
        return str(resolved)

    # ------------------------------------------------------------------
    # Source, BOM, Artifact & Spec File Management
    # ------------------------------------------------------------------
    def import_source_file(
        self,
        src_path: Path | str,
        *,
        source_group: str = "",
        file_md5: str = "",
    ) -> Tuple[Path, str, int, int, bool]:
        """Copy source drawing into `00_原始图纸_Sources/` (deduplicating by path/MD5)."""
        src = Path(src_path).resolve()
        if not src.is_file():
            raise ProjectStoreError(f"源图纸文件不存在：{src}")
        md5_hex, file_size, mtime_ns = compute_file_md5(src)
        sources_resolved = self.sources_dir.resolve()
        if src.is_relative_to(sources_resolved):
            return src, md5_hex, file_size, mtime_ns, False

        sub_rel = sanitize_rel_subpath(source_group)
        safe_name = sanitize_filename(src.name, fallback="drawing", fallback_ext=src.suffix.lower())
        target_rel = sub_rel / safe_name if str(sub_rel) not in ("", ".") else Path(safe_name)

        with self._file_io_lock:
            target = _safe_target_in_dir(self.sources_dir, target_rel)
            if target.is_file():
                existing_md5, _, _ = compute_file_md5(target)
                if existing_md5 == md5_hex:
                    return target, md5_hex, file_size, mtime_ns, False
                stem, ext = os.path.splitext(safe_name)
                disamb_name = sanitize_filename(
                    f"{stem}_{md5_hex[:8]}{ext}",
                    fallback=f"drawing_{md5_hex[:8]}",
                    fallback_ext=ext,
                )
                disamb_rel = sub_rel / disamb_name if str(sub_rel) not in ("", ".") else Path(disamb_name)
                target = _safe_target_in_dir(self.sources_dir, disamb_rel)
                if target.is_file():
                    existing_md5, _, _ = compute_file_md5(target)
                    if existing_md5 == md5_hex:
                        return target, md5_hex, file_size, mtime_ns, False

            _atomic_copy_file(src, target)
            return target, md5_hex, file_size, mtime_ns, True

    def import_bom_file(self, bom_path: Path | str) -> Tuple[Path, str, int]:
        """Copy BOM Excel file into `00_BOM/` and record relative path & MD5 in metadata."""
        src = Path(bom_path).resolve()
        if not src.is_file():
            raise ProjectStoreError(f"BOM 文件不存在：{src}")
        md5_hex, file_size, _mtime = compute_file_md5(src)
        safe_name = sanitize_filename(src.name, fallback="bom.xlsx", fallback_ext=".xlsx")
        dst = _safe_target_in_dir(self.bom_dir, safe_name)
        if src != dst:
            _atomic_copy_file(src, dst)
        rel = self.to_rel_path(str(dst))
        with self._lock:
            self._ensure_open()
            now = _now_iso()
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('bom_rel_path', ?)",
                    (rel,),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('bom_md5', ?)",
                    (md5_hex,),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('updated_at', ?)",
                    (now,),
                )
        return dst, md5_hex, file_size

    def resolve_bom_path(self) -> Optional[Path]:
        """Resolve stored `bom_rel_path` strictly inside `00_BOM/` if present on disk."""
        rel = self.get_meta("bom_rel_path", "")
        if not rel:
            return None
        try:
            resolved, _clean_rel = _validate_rel_path_for_column(self.root, rel, "bom_rel_path")
        except ProjectStoreError as exc:
            logger.warning("忽略非法 BOM 相对路径 (%s): %s", rel, exc)
            return None
        return resolved if resolved.is_file() else None

    def copy_artifact_into_package(
        self,
        src_path: Path | str,
        target_subdir: Path,
        *,
        source_group: str = "",
    ) -> Optional[Path]:
        """Copy an existing artifact file into `target_subdir` inside the package root (disambiguating collisions)."""
        if not src_path:
            return None
        src = Path(src_path).resolve()
        if not src.is_file():
            return None
        target_base = target_subdir.resolve()
        if not target_base.is_relative_to(self.root) or target_base == self.root:
            raise ProjectStoreError(f"非法目标子目录：{target_subdir}")
        if src.is_relative_to(self.root):
            return src
        sub_rel = sanitize_rel_subpath(source_group)
        safe_name = sanitize_filename(src.name, fallback="artifact", fallback_ext=src.suffix.lower())
        rel = sub_rel / safe_name if str(sub_rel) not in ("", ".") else Path(safe_name)
        src_md5 = compute_file_md5(src)[0]
        with self._file_io_lock:
            dst = _safe_target_in_dir(target_base, rel)
            if dst.is_file():
                if compute_file_md5(dst)[0] == src_md5:
                    return dst
                stem, ext = os.path.splitext(safe_name)
                disamb_name = sanitize_filename(
                    f"{stem}_{src_md5[:8]}{ext}",
                    fallback=f"artifact_{src_md5[:8]}",
                    fallback_ext=ext,
                )
                disamb_rel = sub_rel / disamb_name if str(sub_rel) not in ("", ".") else Path(disamb_name)
                dst = _safe_target_in_dir(target_base, disamb_rel)
                if dst.is_file() and compute_file_md5(dst)[0] == src_md5:
                    return dst
            _atomic_copy_file(src, dst)
            return dst

    def sync_spec_files(self, tasks: Sequence[TaskRecord]) -> Dict[str, str]:
        """Write/update `00_图纸解析规格_Specs/<safe_dno>.json` incrementally for tasks with valid spec_json."""
        with self._lock:
            self.specs_dir.mkdir(parents=True, exist_ok=True)
            valid_entries: List[Tuple[TaskRecord, str, str]] = []
            stem_counts: Dict[str, int] = {}

            for task in tasks:
                raw_content = task.spec_json or ""
                raw_stripped = raw_content.strip()
                if not raw_stripped:
                    self._spec_file_cache.pop(task.task_id, None)
                    continue
                cached = self._spec_file_cache.get(task.task_id)
                if cached is None or cached[0] != raw_content:
                    try:
                        BlueprintSpec.model_validate_json(raw_stripped)
                    except Exception:
                        self._spec_file_cache.pop(task.task_id, None)
                        continue
                base_label = (
                    (task.drawing_number or "").strip()
                    or (Path(task.source_path or task.image_path).stem if (task.source_path or task.image_path) else "")
                    or task.task_id
                )
                if base_label.lower().endswith(".json"):
                    base_label = base_label[:-5]
                base_stem = sanitize_spec_stem(base_label, fallback=sanitize_spec_stem(task.task_id, fallback="spec"))
                if base_stem.lower().endswith(".json"):
                    base_stem = base_stem[:-5]
                key = base_stem.lower()
                stem_counts[key] = stem_counts.get(key, 0) + 1
                valid_entries.append((task, base_stem, raw_content))

            spec_rel_map: Dict[str, str] = {}
            specs_dir_clean = not _is_link_or_reparse_point(self.specs_dir)
            for task, base_stem, raw_content in valid_entries:
                if stem_counts.get(base_stem.lower(), 0) > 1:
                    tid_safe = sanitize_filename(task.task_id, fallback="item")
                    fname = sanitize_filename(
                        f"{base_stem}_{tid_safe}.json",
                        fallback=f"spec_{tid_safe}.json",
                        fallback_ext=".json",
                    )
                else:
                    fname = sanitize_filename(f"{base_stem}.json", fallback="spec.json", fallback_ext=".json")

                cand = self.specs_dir / fname
                if (
                    specs_dir_clean
                    and "/" not in fname
                    and "\\" not in fname
                    and ".." not in fname
                    and cand.parent == self.specs_dir
                    and not _is_link_or_reparse_point(cand)
                ):
                    target = cand
                else:
                    target = _safe_target_in_dir(self.root, Path(SPECS_DIR_NAME) / fname)
                    if target.parent != self.specs_dir.resolve():
                        raise ProjectStoreError(f"规格目录存在越界符号链接/联接点，拒绝写入：{fname}")

                target_str = str(target)
                cached = self._spec_file_cache.get(task.task_id)
                if cached is not None and cached[0] == raw_content and cached[1] == target_str:
                    try:
                        st = os.stat(target_str)
                        if int(st.st_size) == cached[2] and int(st.st_mtime_ns) == cached[3]:
                            spec_rel_map[task.task_id] = cached[4]
                            continue
                    except OSError:
                        pass

                need_write = True
                if target.is_file():
                    try:
                        if target.read_text(encoding="utf-8") == raw_content:
                            need_write = False
                    except OSError:
                        need_write = True
                if need_write:
                    atomic_write_text(target, raw_content, encoding="utf-8")
                rel_path = self.to_rel_path(target_str)
                try:
                    st_after = os.stat(target_str)
                    self._spec_file_cache[task.task_id] = (
                        raw_content,
                        target_str,
                        int(st_after.st_size),
                        int(st_after.st_mtime_ns),
                        rel_path,
                    )
                except OSError:
                    self._spec_file_cache.pop(task.task_id, None)
                spec_rel_map[task.task_id] = rel_path

            active_ids = set(spec_rel_map.keys())
            for stale_tid in list(self._spec_file_cache.keys()):
                if stale_tid not in active_ids:
                    self._spec_file_cache.pop(stale_tid, None)

            return spec_rel_map

    # ------------------------------------------------------------------
    # Tasks & Snapshots Persistence
    # ------------------------------------------------------------------
    def save_tasks(self, tasks: Sequence[TaskRecord]) -> Dict[str, str]:
        """Incrementally persist task queue to `.bp2sw_project.db` with relative POSIX paths and live-sync spec JSONs."""
        with self._lock:
            self._ensure_open()
            spec_rel_map = self.sync_spec_files(tasks)
            now = _now_iso()
            try:
                if not self._saved_row_cache_ready:
                    self._saved_row_cache.clear()
                    self._known_spec_rels.clear()
                    for row in self._conn.execute(
                        "SELECT task_id, position, record_json, updated_at, original_filename, spec_rel_path FROM drawings"
                    ).fetchall():
                        tid = str(row["task_id"])
                        s_rel = str(row["spec_rel_path"] or "")
                        self._saved_row_cache[tid] = (
                            str(row["record_json"]),
                            int(row["position"]),
                            s_rel,
                            str(row["updated_at"]),
                            str(row["original_filename"] or ""),
                        )
                        if s_rel:
                            self._known_spec_rels.add(s_rel)
                    self._saved_row_cache_ready = True

                keep_ids: Set[str] = {t.task_id for t in tasks}
                deleted_ids: List[str] = [
                    old_tid for old_tid in self._saved_row_cache.keys() if old_tid not in keep_ids
                ]
                dirty_rows: List[Tuple[int, TaskRecord, str, str, str, str]] = []
                for pos, task in enumerate(tasks):
                    rec_json = task.model_dump_json()
                    spec_rel = spec_rel_map.get(task.task_id, "")
                    prev = self._saved_row_cache.get(task.task_id)
                    if prev is not None and prev[0] == rec_json and prev[1] == pos and prev[2] == spec_rel:
                        continue
                    updated_at = (
                        prev[3]
                        if (prev is not None and prev[0] == rec_json and prev[2] == spec_rel)
                        else now
                    )
                    src_for_name = task.source_path or task.image_path
                    orig_fname = Path(src_for_name).name if src_for_name else (prev[4] if prev else "")
                    dirty_rows.append((pos, task, rec_json, spec_rel, updated_at, orig_fname))

                if deleted_ids or dirty_rows:
                    with self._conn:
                        for old_tid in deleted_ids:
                            self._conn.execute("DELETE FROM drawings WHERE task_id = ?", (old_tid,))

                        for pos, task, rec_json, spec_rel, updated_at, orig_fname in dirty_rows:
                            rel_vals = {
                                col: self.to_rel_path(getattr(task, attr, ""))
                                for attr, col in _TASK_REL_PATH_COLUMNS
                            }
                            self._conn.execute(
                                """
                                INSERT OR REPLACE INTO drawings (
                                    task_id, position, drawing_number, part_name, material, source_group,
                                    custom_group, tags, manual_non_part,
                                    original_filename,
                                    source_rel_path, image_rel_path, dxf_rel_path, spec_rel_path,
                                    part_rel_path, step_rel_path, drawing_rel_path, pdf_rel_path,
                                    dwg_rel_path, preview_3d_rel_path, preview_drw_rel_path,
                                    file_md5, file_size, mtime_ns, md5_state,
                                    previous_md5, previous_spec_json, previous_custom_script,
                                    record_json, updated_at
                                ) VALUES (
                                    ?, ?, ?, ?, ?, ?,
                                    ?, ?, ?,
                                    ?,
                                    ?, ?, ?, ?,
                                    ?, ?, ?, ?,
                                    ?, ?, ?,
                                    ?, ?, ?, ?,
                                    ?, ?, ?,
                                    ?, ?
                                )
                                """,
                                (
                                    task.task_id,
                                    pos,
                                    task.drawing_number,
                                    task.part_name,
                                    task.material,
                                    task.source_group,
                                    task.custom_group,
                                    json.dumps(task.tags, ensure_ascii=False),
                                    1 if task.manual_non_part else 0,
                                    orig_fname,
                                    rel_vals["source_rel_path"],
                                    rel_vals["image_rel_path"],
                                    rel_vals["dxf_rel_path"],
                                    spec_rel,
                                    rel_vals["part_rel_path"],
                                    rel_vals["step_rel_path"],
                                    rel_vals["drawing_rel_path"],
                                    rel_vals["pdf_rel_path"],
                                    rel_vals["dwg_rel_path"],
                                    rel_vals["preview_3d_rel_path"],
                                    rel_vals["preview_drw_rel_path"],
                                    task.file_md5,
                                    int(task.file_size or 0),
                                    int(task.file_mtime_ns or 0),
                                    task.md5_state,
                                    task.previous_md5,
                                    task.previous_spec_json,
                                    task.previous_custom_script,
                                    rec_json,
                                    updated_at,
                                ),
                            )
                        self._conn.execute(
                            "INSERT OR REPLACE INTO project_meta(key, value) VALUES ('updated_at', ?)",
                            (now,),
                        )

                    for old_tid in deleted_ids:
                        self._saved_row_cache.pop(old_tid, None)
                    for pos, task, rec_json, spec_rel, updated_at, orig_fname in dirty_rows:
                        self._saved_row_cache[task.task_id] = (
                            rec_json,
                            pos,
                            spec_rel,
                            updated_at,
                            orig_fname,
                        )
            except sqlite3.Error as exc:
                self._saved_row_cache.clear()
                self._saved_row_cache_ready = False
                self._known_spec_rels.clear()
                raise ProjectStoreError(f"保存任务到项目数据库失败：{exc}") from exc

            # Remove stale previously-managed spec JSONs that are no longer referenced
            old_spec_rels = set(self._known_spec_rels)
            active_spec_rels = set(spec_rel_map.values())
            if old_spec_rels != active_spec_rels:
                self._known_spec_rels = active_spec_rels
                self._prune_stale_spec_files(old_spec_rels, active_spec_rels)

        return spec_rel_map

    def _prune_stale_spec_files(self, old_spec_rels: Set[str], active_spec_rels: Set[str]) -> None:
        for stale_rel in old_spec_rels - active_spec_rels:
            try:
                stale_path, _clean = _validate_rel_path_for_column(self.root, stale_rel, "spec_rel_path")
                if stale_path.is_file() and stale_path.parent.resolve() == self.specs_dir.resolve():
                    stale_path.unlink()
            except (ProjectStoreError, OSError):
                pass

    def _hydrate_task_from_row(
        self,
        row: sqlite3.Row,
        *,
        reingest_missing_previews: bool = True,
    ) -> TaskRecord:
        try:
            raw_json = str(row["record_json"])
            task = TaskRecord.model_validate_json(raw_json)
        except (ValidationError, ValueError, TypeError) as exc:
            tid = str(row["task_id"]) if "task_id" in row.keys() else "?"
            raise ProjectStoreError(f"项目数据库中的图纸记录 JSON 已损坏 (task_id={tid})：{exc}") from exc

        row_keys = set(row.keys())
        try:
            raw_dict = json.loads(raw_json)
            if not isinstance(raw_dict, dict):
                raw_dict = {}
        except json.JSONDecodeError:
            raw_dict = {}
        if "custom_group" in row_keys and "custom_group" not in raw_dict:
            col_cg = str(row["custom_group"] or "").strip()
            if col_cg:
                task.custom_group = col_cg
        if "tags" in row_keys and "tags" not in raw_dict:
            col_tags = normalize_task_tags(row["tags"])
            if col_tags:
                task.tags = col_tags
        if "manual_non_part" in row_keys and "manual_non_part" not in raw_dict:
            if bool(row["manual_non_part"]):
                task.manual_non_part = True

        for attr, col in _TASK_REL_PATH_COLUMNS:
            rel_val = str(row[col] or "").strip()
            if rel_val:
                try:
                    resolved, _clean = _validate_rel_path_for_column(self.root, rel_val, col)
                    setattr(task, attr, str(resolved))
                except ProjectStoreError as exc:
                    logger.warning("忽略并清空非法相对路径 (%s=%r): %s", col, rel_val, exc)
                    setattr(task, attr, "")

        if task.source_path and os.path.isfile(task.source_path):
            if task.source_kind == "image" and (not task.image_path or not os.path.isfile(task.image_path)):
                task.image_path = task.source_path
            elif reingest_missing_previews and (not task.image_path or not os.path.isfile(task.image_path)):
                try:
                    ing = ingest_source_file(task.source_path, str(self.root))
                    task.image_path = ing.render_png_path
                    task.source_kind = ing.source_kind
                    if ing.dxf_path:
                        task.dxf_path = ing.dxf_path
                    if getattr(ing, "part_crop_png_path", ""):
                        task.part_crop_path = ing.part_crop_png_path
                    if ing.vector_summary and not task.vector_summary:
                        task.vector_summary = ing.vector_summary
                except Exception as exc:
                    logger.warning("重渲染项目包图纸预览失败 (%s): %s", task.source_path, exc)
        return task

    def load_tasks(self, *, reingest_missing_previews: bool = True) -> List[TaskRecord]:
        """Load tasks from `.bp2sw_project.db`, resolving all relative paths against current root."""
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute(
                    "SELECT * FROM drawings ORDER BY position ASC, rowid ASC"
                ).fetchall()
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取项目数据库图纸列表失败：{exc}") from exc
            return [
                self._hydrate_task_from_row(row, reingest_missing_previews=reingest_missing_previews)
                for row in rows
            ]

    def list_drawing_entries(self) -> List[Dict[str, Any]]:
        """Return lightweight drawing metadata + TaskRecord for reconciliation."""
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute(
                    "SELECT * FROM drawings ORDER BY position ASC, rowid ASC"
                ).fetchall()
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取项目数据库图纸条目失败：{exc}") from exc
            out: List[Dict[str, Any]] = []
            for row in rows:
                task = self._hydrate_task_from_row(row, reingest_missing_previews=False)
                out.append(
                    {
                        "task": task,
                        "original_filename": str(row["original_filename"] or ""),
                        "source_rel_path": str(row["source_rel_path"] or ""),
                        "spec_rel_path": str(row["spec_rel_path"] or ""),
                        "updated_at": str(row["updated_at"] or ""),
                    }
                )
            return out

    def save_folder_snapshot(
        self,
        folder_path: Path | str,
        files_map: Dict[str, Dict[str, Any]],
        *,
        bom_path: str = "",
        merge_existing: bool = True,
    ) -> None:
        folder_abs = os.path.abspath(str(folder_path))
        fkey = _norm_path_key(folder_abs)
        now = _now_iso()
        with self._lock:
            self._ensure_open()
            try:
                merged_files: Dict[str, Dict[str, Any]] = {}
                eff_bom = bom_path
                if merge_existing:
                    row = self._conn.execute(
                        "SELECT bom_path, files_json FROM folder_snapshots WHERE folder_key = ?",
                        (fkey,),
                    ).fetchone()
                    if row is not None:
                        if not eff_bom:
                            eff_bom = str(row["bom_path"] or "")
                        try:
                            prev = json.loads(row["files_json"])
                            if isinstance(prev, dict):
                                merged_files.update(prev)
                        except json.JSONDecodeError:
                            pass
                lower_to_key = {k.lower(): k for k in merged_files}
                for fname, entry in files_map.items():
                    old_k = lower_to_key.get(fname.lower())
                    if old_k is not None and old_k != fname:
                        merged_files.pop(old_k, None)
                    merged_files[fname] = dict(entry)
                    lower_to_key[fname.lower()] = fname

                with self._conn:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO folder_snapshots(folder_key, folder_path, bom_path, files_json, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            fkey,
                            folder_abs,
                            eff_bom,
                            json.dumps(merged_files, ensure_ascii=False),
                            now,
                        ),
                    )
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"保存目录快照失败：{exc}") from exc

    def load_folder_snapshots(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            self._ensure_open()
            try:
                rows = self._conn.execute("SELECT * FROM folder_snapshots").fetchall()
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取目录快照失败：{exc}") from exc
            out: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                try:
                    files = json.loads(row["files_json"])
                    if not isinstance(files, dict):
                        files = {}
                except json.JSONDecodeError:
                    files = {}
                out[str(row["folder_key"])] = {
                    "folder_path": str(row["folder_path"]),
                    "bom_path": str(row["bom_path"] or ""),
                    "files": files,
                    "updated_at": str(row["updated_at"] or ""),
                }
            return out

    # ------------------------------------------------------------------
    # Rolling Atomic SQLite Backups & Restore
    # ------------------------------------------------------------------
    def _backup_pattern(self) -> re.Pattern[str]:
        return re.compile(
            r"^.+_(\d{8}_\d{6}_\d{3})(?:_(\d+))?\.db$",
            re.IGNORECASE,
        )

    def _next_backup_path(self) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now()
        stamp = now.strftime("%Y%m%d_%H%M%S") + f"_{now.microsecond // 1000:03d}"
        base_name = f"{self.package_name}_{stamp}.db"
        cand = self.backup_dir / base_name
        if not cand.exists():
            return cand
        seq = 1
        while True:
            cand = self.backup_dir / f"{self.package_name}_{stamp}_{seq:02d}.db"
            if not cand.exists():
                return cand
            seq += 1

    def create_backup(self, max_backups: Optional[int] = None) -> Path:
        """Create a crash-safe SQLite backup inside `.bp2sw_backups/` and prune oldest backups."""
        keep = max(1, int(max_backups if max_backups is not None else self.max_backups))
        with self._lock:
            self._ensure_open()
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            final_path = self._next_backup_path()
            tmp_path = (
                self.backup_dir
                / f".{final_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
            )
            dst_conn: Optional[sqlite3.Connection] = None
            try:
                dst_conn = sqlite3.connect(str(tmp_path), timeout=5.0)
                self._conn.backup(dst_conn)
                dst_conn.commit()
            except sqlite3.Error as exc:
                if dst_conn is not None:
                    try:
                        dst_conn.close()
                    except sqlite3.Error:
                        pass
                    dst_conn = None
                for suffix in ("", "-wal", "-shm", "-journal"):
                    p_tmp = Path(str(tmp_path) + suffix)
                    if p_tmp.exists():
                        try:
                            p_tmp.unlink()
                        except OSError:
                            pass
                raise ProjectStoreError(f"创建项目数据库备份失败：{exc}") from exc
            except Exception:
                if dst_conn is not None:
                    try:
                        dst_conn.close()
                    except sqlite3.Error:
                        pass
                    dst_conn = None
                for suffix in ("", "-wal", "-shm", "-journal"):
                    p_tmp = Path(str(tmp_path) + suffix)
                    if p_tmp.exists():
                        try:
                            p_tmp.unlink()
                        except OSError:
                            pass
                raise
            finally:
                if dst_conn is not None:
                    dst_conn.close()
            os.replace(tmp_path, final_path)

            # Prune oldest backups beyond `keep`
            backups = self.list_backups()
            for stale in backups[keep:]:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    p_stale = Path(str(stale.path) + suffix)
                    if p_stale.exists():
                        try:
                            p_stale.unlink()
                        except OSError:
                            pass
            return final_path

    def list_backups(self) -> List[BackupInfo]:
        """List rolling backups inside `.bp2sw_backups/` sorted newest-first (survives folder rename)."""
        if not self.backup_dir.is_dir():
            return []
        pat = self._backup_pattern()
        found: List[Tuple[Tuple[str, int, str], BackupInfo]] = []
        try:
            entries = list(self.backup_dir.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_file() or entry.name.startswith("."):
                continue
            m = pat.match(entry.name)
            if not m:
                continue
            ts_raw = m.group(1)
            seq_num = int(m.group(2)) if m.group(2) else 0
            try:
                st = entry.stat()
                size_bytes = int(st.st_size)
            except OSError:
                continue
            try:
                dt = datetime.datetime.strptime(ts_raw[:15], "%Y%m%d_%H%M%S")
                created_at = f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.{ts_raw[16:]}"
            except ValueError:
                created_at = ts_raw
            info = BackupInfo(
                path=entry.resolve(),
                filename=entry.name,
                size_bytes=size_bytes,
                created_at=created_at,
            )
            found.append(((ts_raw, seq_num, entry.name), info))
        found.sort(key=lambda item: item[0], reverse=True)
        return [info for _key, info in found]

    def restore_from_backup(
        self,
        backup_path: Path | str,
        max_backups: Optional[int] = None,
    ) -> Path:
        """Validate backup integrity/schema, take a safety backup, restore via sqlite3.backup(), and prune stale specs."""
        bp = Path(backup_path).resolve()
        validate_project_db_file(bp)
        with self._lock:
            self._ensure_open()
            try:
                old_spec_rels = {
                    str(r["spec_rel_path"])
                    for r in self._conn.execute(
                        "SELECT spec_rel_path FROM drawings WHERE spec_rel_path != ''"
                    ).fetchall()
                }
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"读取当前数据库规格索引失败：{exc}") from exc

            safety_backup = self.create_backup(max_backups=max_backups)
            src_conn: Optional[sqlite3.Connection] = None
            try:
                src_conn = sqlite3.connect(str(bp), timeout=5.0)
                src_conn.execute("PRAGMA busy_timeout = 5000")
                src_conn.backup(self._conn)
                self._conn.commit()
                self._apply_pragmas()
                with self._conn:
                    self._migrate_drawings_columns()
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"从备份恢复项目数据库失败 ({bp.name})：{exc}") from exc
            finally:
                if src_conn is not None:
                    src_conn.close()

            self._invalidate_persistence_caches()
            restored_tasks = self.load_tasks(reingest_missing_previews=False)
            new_spec_map = self.sync_spec_files(restored_tasks)
            self._prune_stale_spec_files(old_spec_rels, set(new_spec_map.values()))
            return safety_backup

    # ------------------------------------------------------------------
    # Export ZIP & Merge External Package
    # ------------------------------------------------------------------
    def export_zip(self, dest_zip_path: Path | str) -> Path:
        """Archive the entire `.bp2sw` package into a crash-consistent `.zip` file."""
        dest = Path(dest_zip_path).resolve()
        if dest.is_relative_to(self.root):
            raise ProjectStoreError("导出 ZIP 目标路径不能位于当前项目包目录内部。")
        dest.parent.mkdir(parents=True, exist_ok=True)

        skip_root_files = {
            PROJECT_DB_NAME.lower(),
            f"{PROJECT_DB_NAME}-wal".lower(),
            f"{PROJECT_DB_NAME}-shm".lower(),
            f"{PROJECT_DB_NAME}-journal".lower(),
        }

        with self._lock:
            self._ensure_open()
            stage_dir = Path(tempfile.mkdtemp(prefix="bp2sw_zip_"))
            clean_db = stage_dir / PROJECT_DB_NAME
            tmp_zip = (
                dest.parent
                / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
            )
            try:
                dst_conn = sqlite3.connect(str(clean_db), timeout=5.0)
                try:
                    self._conn.backup(dst_conn)
                    dst_conn.commit()
                finally:
                    dst_conn.close()

                pkg_arc_root = self.root.name
                with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    # Write crash-consistent DB snapshot first
                    zf.write(clean_db, arcname=f"{pkg_arc_root}/{PROJECT_DB_NAME}")

                    # Ensure standard directories exist in archive even when empty
                    for sub in STANDARD_PACKAGE_SUBDIRS:
                        sub_dir = self.root / sub
                        if sub_dir.is_dir():
                            zf.writestr(f"{pkg_arc_root}/{sub}/", b"")

                    for cur_dir, dirnames, filenames in os.walk(self.root):
                        dirnames.sort()
                        filenames.sort()
                        cur_path = Path(cur_dir)
                        rel_dir = cur_path.relative_to(self.root)
                        for fn in filenames:
                            low = fn.lower()
                            if low.endswith(".tmp"):
                                continue
                            if str(rel_dir) == "." and low in skip_root_files:
                                continue
                            if low.endswith(("-wal", "-shm", "-journal")) and PROJECT_DB_NAME.lower() in low:
                                continue
                            full_p = cur_path / fn
                            rel_posix = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
                            zf.write(full_p, arcname=f"{pkg_arc_root}/{rel_posix}")

                os.replace(tmp_zip, dest)
                return dest
            except sqlite3.Error as exc:
                if tmp_zip.exists():
                    try:
                        tmp_zip.unlink()
                    except OSError:
                        pass
                raise ProjectStoreError(f"导出项目包压缩档失败：{exc}") from exc
            except Exception:
                if tmp_zip.exists():
                    try:
                        tmp_zip.unlink()
                    except OSError:
                        pass
                raise
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

    @staticmethod
    def import_zip(
        zip_path: Path | str,
        dest_parent: Path | str,
        *,
        max_members: int = 20000,
        max_total_bytes: int = 2 * 1024 * 1024 * 1024,
        max_single_file_bytes: int = 512 * 1024 * 1024,
    ) -> Path:
        """Safely extract and validate a `.bp2sw` project package ZIP into `dest_parent`."""
        src_zip = Path(zip_path).resolve()
        if not src_zip.is_file():
            raise ProjectStoreError(f"未找到 ZIP 压缩档：{src_zip}")
        parent_p = Path(dest_parent).resolve()
        parent_p.mkdir(parents=True, exist_ok=True)

        stage_dir = Path(tempfile.mkdtemp(prefix=".bp2sw_import_", dir=str(parent_p)))
        try:
            with zipfile.ZipFile(src_zip, "r") as zf:
                members = zf.infolist()
                if not members:
                    raise ProjectStoreError("ZIP 压缩档为空。")
                if len(members) > max_members:
                    raise ProjectStoreError(
                        f"ZIP 文件数量超过安全上限（{len(members)} > {max_members}），已拒绝导入。"
                    )

                top_dirs: Set[str] = set()
                declared_total = 0
                validated: List[Tuple[zipfile.ZipInfo, str, bool]] = []
                for info in members:
                    raw_name = info.filename
                    if not raw_name or "\x00" in raw_name:
                        raise ProjectStoreError(f"ZIP 内包含非法空字节路径，已拒绝解压：{raw_name!r}")
                    if raw_name.startswith(("/", "\\")):
                        raise ProjectStoreError(f"ZIP 内包含绝对路径，已拒绝解压：{raw_name}")
                    if ":" in raw_name:
                        raise ProjectStoreError(f"ZIP 内包含盘符或 NTFS 数据流字符 ':'，已拒绝解压：{raw_name}")
                    mode_bits = (info.external_attr >> 16) & 0o170000
                    if stat.S_ISLNK(mode_bits):
                        raise ProjectStoreError(f"ZIP 内包含符号链接，已拒绝解压：{raw_name}")
                    norm_name = raw_name.replace("\\", "/")
                    parts = [pt for pt in norm_name.split("/") if pt and pt != "."]
                    if not parts:
                        continue
                    if any(pt == ".." for pt in parts):
                        raise ProjectStoreError(f"ZIP 内包含目录穿越路径，已拒绝解压：{raw_name}")
                    rel_posix = "/".join(parts)
                    if info.is_dir():
                        validated.append((info, rel_posix, True))
                        top_dirs.add(parts[0])
                        continue
                    if info.file_size < 0 or info.file_size > max_single_file_bytes:
                        raise ProjectStoreError(
                            f"ZIP 内单个文件超过大小上限（{raw_name}），已拒绝导入。"
                        )
                    declared_total += info.file_size
                    if declared_total > max_total_bytes:
                        raise ProjectStoreError("ZIP 解压总大小超过安全上限，已拒绝导入。")
                    validated.append((info, rel_posix, False))
                    top_dirs.add(parts[0])

                if not validated:
                    raise ProjectStoreError("ZIP 压缩档不包含有效文件。")

                single_top_dir = (
                    len(top_dirs) == 1
                    and all(
                        (is_dir and rel == next(iter(top_dirs))) or rel.startswith(next(iter(top_dirs)) + "/")
                        for _info, rel, is_dir in validated
                    )
                )
                extract_base = stage_dir if single_top_dir else (stage_dir / ensure_package_dir_name(src_zip.stem))
                extract_base.mkdir(parents=True, exist_ok=True)
                extract_base_resolved = extract_base.resolve()

                actual_total = 0
                for info, rel_posix, is_dir in validated:
                    target = (extract_base / rel_posix).resolve()
                    if not target.is_relative_to(extract_base_resolved):
                        raise ProjectStoreError(f"ZIP 路径越界，已拒绝解压：{info.filename}")
                    if is_dir:
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    file_written = 0
                    with zf.open(info, "r") as src_fh, open(target, "wb") as dst_fh:
                        while True:
                            chunk = src_fh.read(65536)
                            if not chunk:
                                break
                            file_written += len(chunk)
                            actual_total += len(chunk)
                            if file_written > max_single_file_bytes:
                                raise ProjectStoreError(
                                    f"ZIP 文件实际解压大小超过单文件上限（{info.filename}），已中止导入。"
                                )
                            if actual_total > max_total_bytes:
                                raise ProjectStoreError("ZIP 实际解压总大小超过安全上限，已中止导入。")
                            dst_fh.write(chunk)

            if single_top_dir:
                top_name = next(iter(top_dirs))
                staged_pkg = stage_dir / top_name
                dest_pkg = parent_p / top_name
            else:
                staged_pkg = extract_base
                dest_pkg = parent_p / extract_base.name

            if not staged_pkg.is_dir() or not is_project_package_dir(staged_pkg):
                raise ProjectStoreError(f"解压后的目录不是有效的 .bp2sw 设备项目包：{src_zip.name}")
            if dest_pkg.exists():
                raise ProjectStoreError(f"目标项目目录已存在，请先重命名或更换存放目录：\n{dest_pkg}")
            os.replace(staged_pkg, dest_pkg)
            return dest_pkg
        except zipfile.BadZipFile as exc:
            raise ProjectStoreError(f"无效或损坏的 ZIP 压缩档：{exc}") from exc
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    def _copy_package_rel_file(
        self,
        other_root: Path,
        rel_path: str,
        col_name: str,
    ) -> Tuple[Optional[Path], bool]:
        """Copy an allowlisted relative path from `other_root` into `self.root`, disambiguating MD5 collisions."""
        rel = str(rel_path or "").strip()
        if not rel:
            return None, False
        try:
            src, clean_rel = _validate_rel_path_for_column(other_root, rel, col_name)
        except ProjectStoreError as exc:
            logger.warning("合并时拒绝非法内部路径 (%s=%r): %s", col_name, rel, exc)
            return None, False
        if not src.is_file():
            return None, False

        dst, _dst_rel = _validate_rel_path_for_column(self.root, clean_rel, col_name)
        src_md5 = compute_file_md5(src)[0]
        if dst.is_file():
            if compute_file_md5(dst)[0] == src_md5:
                return dst, False
            stem, ext = os.path.splitext(dst.name)
            disamb_name = sanitize_filename(
                f"{stem}_{src_md5[:8]}{ext}",
                fallback=f"artifact_{src_md5[:8]}",
                fallback_ext=ext,
            )
            disamb_rel = (Path(clean_rel).parent / disamb_name).as_posix()
            dst, _ = _validate_rel_path_for_column(self.root, disamb_rel, col_name)
            if dst.is_file() and compute_file_md5(dst)[0] == src_md5:
                return dst, False
        _atomic_copy_file(src, dst)
        return dst, True

    def merge_from(
        self,
        other_pkg_root: Path | str,
        *,
        auto_backup: bool = True,
        max_backups: Optional[int] = None,
    ) -> MergeReport:
        """Merge another `.bp2sw` package into this package (auto-backing up first)."""
        other_root = Path(other_pkg_root).resolve()
        if other_root == self.root:
            raise ProjectStoreError("不能将当前项目包合并到自身。")
        if not other_root.is_dir():
            raise ProjectStoreError(f"待合并的项目包目录不存在：{other_root}")
        other_db_path = other_root / PROJECT_DB_NAME
        other_meta = validate_project_db_file(other_db_path)

        with self._lock:
            self._ensure_open()
            backup_path = self.create_backup(max_backups=max_backups) if auto_backup else None
            added = 0
            updated = 0
            skipped = 0
            files_copied = 0

            # Copy missing BOM if current package lacks one (strictly inside other_root/00_BOM)
            if self.resolve_bom_path() is None:
                other_bom_rel = str(other_meta.get("bom_rel_path") or "").strip()
                if other_bom_rel:
                    try:
                        cand_bom, _ = _validate_rel_path_for_column(other_root, other_bom_rel, "bom_rel_path")
                        if cand_bom.is_file():
                            self.import_bom_file(cand_bom)
                            files_copied += 1
                    except ProjectStoreError as exc:
                        logger.warning("合并时忽略外部项目包非法 BOM 路径 (%s): %s", other_bom_rel, exc)

            src_conn: Optional[sqlite3.Connection] = None
            try:
                src_conn = sqlite3.connect(str(other_db_path), timeout=5.0)
                src_conn.row_factory = sqlite3.Row
                cur_rows = self._conn.execute(
                    "SELECT * FROM drawings ORDER BY position ASC, rowid ASC"
                ).fetchall()
                by_md5: Dict[str, Dict[str, Any]] = {}
                by_tid: Dict[str, Dict[str, Any]] = {}
                used_tids: Set[str] = set()
                max_pos = -1

                for r in cur_rows:
                    t_cur = self._hydrate_task_from_row(r, reingest_missing_previews=False)
                    entry = {
                        "task": t_cur,
                        "position": int(r["position"]),
                        "updated_at": str(r["updated_at"] or ""),
                        "original_filename": str(r["original_filename"] or ""),
                    }
                    used_tids.add(t_cur.task_id)
                    by_tid[t_cur.task_id] = entry
                    md5_k = (t_cur.file_md5 or "").strip().lower()
                    if md5_k and md5_k not in by_md5:
                        by_md5[md5_k] = entry
                    max_pos = max(max_pos, int(r["position"]))

                incoming_rows = src_conn.execute(
                    "SELECT * FROM drawings ORDER BY position ASC, rowid ASC"
                ).fetchall()

                def _materialize_incoming_files(inc_task: TaskRecord, inc_row: sqlite3.Row) -> int:
                    copied_here = 0
                    # Clear untrusted absolute paths before resolving strictly from allowlisted relative columns
                    for attr, _col in _TASK_REL_PATH_COLUMNS:
                        setattr(inc_task, attr, "")

                    # 1. Source drawing file -> only from allowlisted `other_root/00_原始图纸_Sources/`
                    src_rel = str(inc_row["source_rel_path"] or "").strip()
                    inc_src_abs: Optional[Path] = None
                    if src_rel:
                        try:
                            cand, _ = _validate_rel_path_for_column(other_root, src_rel, "source_rel_path")
                            if cand.is_file():
                                inc_src_abs = cand
                        except ProjectStoreError as exc:
                            logger.warning("合并时拒绝外部源图非法路径 (%s): %s", src_rel, exc)

                    if inc_src_abs is not None:
                        dest_src, md5_h, sz, m_ns, did_copy = self.import_source_file(
                            inc_src_abs,
                            source_group=inc_task.source_group,
                            file_md5=inc_task.file_md5,
                        )
                        if did_copy:
                            copied_here += 1
                        inc_task.source_path = str(dest_src)
                        inc_task.file_md5 = md5_h
                        inc_task.file_size = sz
                        inc_task.file_mtime_ns = m_ns
                        if inc_task.source_kind == "image":
                            inc_task.image_path = str(dest_src)
                        if inc_task.source_kind == "dxf":
                            inc_task.dxf_path = str(dest_src)

                    # 2. Other allowlisted relative artifacts (parts, drawings, previews, non-raster caches)
                    for attr, col in _TASK_REL_PATH_COLUMNS:
                        if col == "source_rel_path":
                            continue
                        if col == "image_rel_path" and inc_task.source_kind == "image" and inc_task.image_path:
                            continue
                        if col == "dxf_rel_path" and inc_task.source_kind == "dxf" and inc_task.dxf_path:
                            continue
                        rel_val = str(inc_row[col] or "").strip()
                        if not rel_val:
                            continue
                        copied_dst, did_copy = self._copy_package_rel_file(other_root, rel_val, col)
                        if copied_dst is not None:
                            setattr(inc_task, attr, str(copied_dst))
                            if did_copy:
                                copied_here += 1
                    return copied_here

                merged_entries: List[Dict[str, Any]] = [by_tid[str(r["task_id"])] for r in cur_rows]

                for inc_row in incoming_rows:
                    try:
                        inc_task = TaskRecord.model_validate_json(inc_row["record_json"])
                    except (ValidationError, ValueError, TypeError) as exc:
                        raise ProjectStoreError(f"外部项目包图纸记录 JSON 已损坏：{exc}") from exc
                    inc_md5 = (inc_task.file_md5 or str(inc_row["file_md5"] or "")).strip().lower()
                    inc_task.file_md5 = inc_md5
                    inc_updated = str(inc_row["updated_at"] or "")

                    match: Optional[Dict[str, Any]] = None
                    if inc_md5 and inc_md5 in by_md5:
                        match = by_md5[inc_md5]
                    elif inc_task.task_id in by_tid:
                        cand_match = by_tid[inc_task.task_id]
                        cur_md5 = (cand_match["task"].file_md5 or "").strip().lower()
                        if not cur_md5 or not inc_md5 or cur_md5 == inc_md5:
                            match = cand_match

                    if match is None:
                        files_copied += _materialize_incoming_files(inc_task, inc_row)
                        if inc_task.task_id in used_tids:
                            new_tid = str(uuid.uuid4())[:8]
                            while new_tid in used_tids:
                                new_tid = str(uuid.uuid4())[:8]
                            inc_task.task_id = new_tid
                        used_tids.add(inc_task.task_id)
                        max_pos += 1
                        new_entry = {
                            "task": inc_task,
                            "position": max_pos,
                            "updated_at": inc_updated or _now_iso(),
                            "original_filename": str(inc_row["original_filename"] or ""),
                        }
                        merged_entries.append(new_entry)
                        by_tid[inc_task.task_id] = new_entry
                        if inc_task.file_md5:
                            by_md5[inc_task.file_md5] = new_entry
                        added += 1
                        continue

                    existing_task: TaskRecord = match["task"]
                    existing_has_spec = bool((existing_task.spec_json or "").strip())
                    incoming_has_spec = bool((inc_task.spec_json or "").strip())
                    should_update = (not existing_has_spec and incoming_has_spec) or (
                        inc_updated > match["updated_at"]
                        and (incoming_has_spec or not existing_has_spec)
                    )
                    if not should_update:
                        skipped += 1
                        continue

                    files_copied += _materialize_incoming_files(inc_task, inc_row)
                    # Preserve existing local artifacts if incoming lacks them
                    for attr, _col in _TASK_REL_PATH_COLUMNS:
                        inc_val = getattr(inc_task, attr, "")
                        cur_val = getattr(existing_task, attr, "")
                        if (not inc_val or not os.path.isfile(inc_val)) and cur_val and os.path.isfile(cur_val):
                            setattr(inc_task, attr, cur_val)
                    inc_task.task_id = existing_task.task_id
                    match["task"] = inc_task
                    match["updated_at"] = inc_updated or _now_iso()
                    if inc_task.file_md5:
                        by_md5[inc_task.file_md5] = match
                    updated += 1

                # Merge folder snapshots
                for snap_row in src_conn.execute("SELECT * FROM folder_snapshots").fetchall():
                    try:
                        snap_files = json.loads(snap_row["files_json"])
                    except json.JSONDecodeError:
                        snap_files = {}
                    if isinstance(snap_files, dict):
                        self.save_folder_snapshot(
                            str(snap_row["folder_path"]),
                            snap_files,
                            bom_path=str(snap_row["bom_path"] or ""),
                            merge_existing=True,
                        )
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"合并外部项目包失败：{exc}") from exc
            finally:
                if src_conn is not None:
                    src_conn.close()

            # Save merged tasks + live-sync specs
            merged_entries.sort(key=lambda e: e["position"])
            ordered_tasks = [e["task"] for e in merged_entries]
            self.save_tasks(ordered_tasks)

            # Restore merged timestamps accurately for items we kept
            try:
                with self._conn:
                    for entry in merged_entries:
                        if entry["updated_at"]:
                            self._conn.execute(
                                "UPDATE drawings SET updated_at = ? WHERE task_id = ?",
                                (entry["updated_at"], entry["task"].task_id),
                            )
            except sqlite3.Error as exc:
                raise ProjectStoreError(f"更新合并后时间戳失败：{exc}") from exc
            finally:
                self._invalidate_persistence_caches()

            return MergeReport(
                added=added,
                updated=updated,
                skipped=skipped,
                files_copied=files_copied,
                backup_path=backup_path,
            )

    # ------------------------------------------------------------------
    # Reversible Excluded / Non-Part Directory Sync (Package Mode Only)
    # ------------------------------------------------------------------
    def _has_link_component_in_pkg(self, target: Path) -> bool:
        """Check every path segment from `target` upward to `self.root` for symlinks/junctions."""
        base_res = self.root.resolve()
        cur = target
        while True:
            if _is_link_or_reparse_point(cur):
                return True
            try:
                if cur.resolve() == base_res:
                    return False
            except OSError:
                return True
            parent = cur.parent
            if parent == cur:
                return True
            cur = parent

    @staticmethod
    def _is_case_only_same_entry(src_path: Path, dst_path: Path) -> bool:
        """Return True iff `dst_path` refers to the same single directory entry as `src_path`, differing only by case."""
        if src_path.parent != dst_path.parent:
            return False
        if src_path.name == dst_path.name or src_path.name.casefold() != dst_path.name.casefold():
            return False
        if _is_link_or_reparse_point(dst_path):
            return False
        try:
            if not os.path.samefile(src_path, dst_path):
                return False
            entries = os.listdir(src_path.parent)
        except OSError:
            return False
        same_ci = [e for e in entries if e.casefold() == dst_path.name.casefold()]
        return len(same_ci) == 1 and (dst_path.name not in entries)

    def _safe_move_within_package(self, src: Path, dst: Path) -> None:
        """Atomically move a regular file strictly inside `self.root`, rejecting symlinks/escapes."""
        if self._has_link_component_in_pkg(src) or self._has_link_component_in_pkg(dst):
            raise ProjectStoreError(f"拒绝通过符号链接或联接点移动文件：{src} -> {dst}")
        base_res = self.root.resolve()
        src_res = src.resolve()
        if not src_res.is_relative_to(base_res) or src_res == base_res:
            raise ProjectStoreError(f"拒绝移动项目包之外的文件：{src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if self._has_link_component_in_pkg(dst.parent):
            raise ProjectStoreError(f"目标目录含符号链接或联接点，拒绝写入：{dst.parent}")
        dst_parent_res = dst.parent.resolve()
        dst_res = dst_parent_res / dst.name
        if not dst_res.is_relative_to(base_res) or dst_res == base_res:
            raise ProjectStoreError(f"拒绝移动到项目包之外：{dst}")
        try:
            os.replace(src_res, dst_res)
            if (
                src_res.parent == dst_parent_res
                and src_res.name != dst_res.name
                and src_res.name.casefold() == dst_res.name.casefold()
            ):
                try:
                    cur_entries = os.listdir(dst_parent_res)
                except OSError:
                    cur_entries = [dst_res.name]
                if dst_res.name not in cur_entries:
                    tmp_hop = (
                        dst_parent_res
                        / f".{dst_res.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.case"
                    )
                    os.replace(src_res, tmp_hop)
                    try:
                        os.replace(tmp_hop, dst_res)
                    except Exception:
                        try:
                            os.replace(tmp_hop, src_res)
                        except OSError:
                            pass
                        raise
            return
        except OSError as exc:
            is_cross_dev = exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17
            if not is_cross_dev:
                raise
        src_md5, src_size, _ = compute_file_md5(src_res)
        tmp_dst = (
            dst_res.parent
            / f".{dst_res.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        )
        try:
            with open(src_res, "rb") as rfh, open(tmp_dst, "wb") as wfh:
                shutil.copyfileobj(rfh, wfh, length=MD5_CHUNK_SIZE)
                wfh.flush()
                os.fsync(wfh.fileno())
            tmp_md5, tmp_size, _ = compute_file_md5(tmp_dst)
            if tmp_size != src_size or tmp_md5 != src_md5:
                raise OSError(
                    f"跨盘移动校验不一致 ({src_res.name}: size {tmp_size}!={src_size}, md5 {tmp_md5}!={src_md5})"
                )
            os.replace(tmp_dst, dst_res)
        except Exception:
            try:
                if tmp_dst.exists():
                    tmp_dst.unlink()
            except OSError:
                pass
            raise
        src_res.unlink()

    def _allocate_unique_in_pkg(self, candidate: Path) -> Path:
        """Return `candidate` if free, otherwise append `_2`, `_3`, ... to avoid overwriting."""
        if not candidate.exists() and not _is_link_or_reparse_point(candidate):
            return candidate
        stem, ext = os.path.splitext(candidate.name)
        for idx in range(2, 1000):
            alt = candidate.parent / f"{stem}_{idx}{ext}"
            if not alt.exists() and not _is_link_or_reparse_point(alt):
                return alt
        return candidate.parent / f"{stem}_{uuid.uuid4().hex[:8]}{ext}"

    def _load_excluded_manifest(self) -> Dict[str, Any]:
        mf_path = self.excluded_manifest_path
        if not mf_path.is_file() or _is_link_or_reparse_point(mf_path):
            return {"schema_version": "1.0", "updated_at": "", "tasks": {}}
        try:
            data = json.loads(mf_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取屏蔽目录清单失败 (%s): %s", mf_path, exc)
            return {"schema_version": "1.0", "updated_at": "", "tasks": {}}
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
            return {"schema_version": "1.0", "updated_at": "", "tasks": {}}
        return data

    def _save_excluded_manifest(self, manifest: Dict[str, Any]) -> None:
        tasks_map = manifest.get("tasks")
        if not isinstance(tasks_map, dict):
            tasks_map = {}
            manifest["tasks"] = tasks_map
        if not tasks_map:
            if self.excluded_manifest_path.is_file() and not _is_link_or_reparse_point(
                self.excluded_manifest_path
            ):
                try:
                    self.excluded_manifest_path.unlink()
                except OSError:
                    pass
            return
        self.excluded_dir.mkdir(parents=True, exist_ok=True)
        if self._has_link_component_in_pkg(self.excluded_dir):
            raise ProjectStoreError("屏蔽目录存在符号链接或联接点，拒绝写入清单。")
        manifest["schema_version"] = "1.0"
        manifest["updated_at"] = _now_iso()
        atomic_write_text(
            self.excluded_manifest_path,
            json.dumps(manifest, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _prune_empty_excluded_dirs(self) -> None:
        if not self.excluded_dir.is_dir() or self._has_link_component_in_pkg(self.excluded_dir):
            return
        for cur_dir, _dirnames, _filenames in os.walk(self.excluded_dir, topdown=False, followlinks=False):
            cur_p = Path(cur_dir)
            if _is_link_or_reparse_point(cur_p):
                continue
            try:
                if not any(cur_p.iterdir()):
                    cur_p.rmdir()
            except OSError:
                continue

    def _collect_active_protected_paths(
        self,
        target_task_id: str,
        all_tasks: Sequence[TaskRecord],
    ) -> Set[str]:
        protected: Set[str] = set()
        for other in all_tasks:
            if other.task_id == target_task_id or is_task_non_part(other):
                continue
            for attr in _ALL_TASK_PATH_ATTRS:
                raw = (getattr(other, attr, "") or "").strip()
                if not raw:
                    continue
                try:
                    protected.add(_norm_path_key(raw))
                    res = Path(raw).resolve()
                    protected.add(os.path.normcase(str(res)))
                except OSError:
                    continue
        return protected

    def _derive_original_rel_from_excluded(self, excluded_rel: str) -> str:
        """Fallback mapping when a file lives inside EXCLUDED_DIR_NAME without a manifest record."""
        rel_obj = Path(excluded_rel.replace("\\", "/"))
        parts = rel_obj.parts
        if len(parts) < 3 or parts[0].lower() != EXCLUDED_DIR_NAME.lower():
            return ""
        sub = parts[1].lower()
        rest = parts[2:]
        if sub == EXCLUDED_SOURCES_SUBDIR.lower():
            return Path(SOURCES_DIR_NAME, *rest).as_posix()
        if sub == EXCLUDED_ARTIFACTS_SUBDIR.lower():
            if rest[0].lower() in (PARTS_DIR_NAME.lower(), DRAWINGS_DIR_NAME.lower()):
                return Path(*rest).as_posix()
        return ""

    def move_task_to_excluded(
        self,
        task: TaskRecord,
        all_tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Move package-internal source/artifact files of an excluded task into `98_非零件与屏蔽图纸_Excluded`."""
        result: Dict[str, Any] = {
            "status": "ok",
            "reason": "",
            "task_id": task.task_id,
            "moved": [],
            "skipped": [],
            "skipped_external": [],
            "protected": [],
            "errors": [],
        }
        if not self.is_package_mode():
            result["status"] = "skipped"
            result["reason"] = "not_package_mode"
            return result

        with self._file_io_lock:
            base_res = self.root.resolve()
            sources_res = self.sources_dir.resolve()
            parts_res = self.parts_dir.resolve()
            drawings_res = self.drawings_dir.resolve()
            excluded_res = self.excluded_dir.resolve()
            protected = self._collect_active_protected_paths(task.task_id, all_tasks)

            # Group attributes by normalized physical source path so shared aliases move once
            groups: Dict[str, Dict[str, Any]] = {}
            ordered_keys: List[str] = []

            candidates: List[Tuple[str, str]] = [
                *((a, "source") for a in _EXCLUDED_SOURCE_ATTRS),
                *((a, "artifact") for a in _EXCLUDED_ARTIFACT_ATTRS),
            ]
            for attr, cat in candidates:
                raw = (getattr(task, attr, "") or "").strip()
                if not raw:
                    continue
                norm_k = _norm_path_key(raw)
                if norm_k not in groups:
                    groups[norm_k] = {"raw": raw, "category": cat, "attrs": [attr]}
                    ordered_keys.append(norm_k)
                else:
                    if attr not in groups[norm_k]["attrs"]:
                        groups[norm_k]["attrs"].append(attr)

            manifest = self._load_excluded_manifest()
            tasks_map: Dict[str, Any] = manifest.setdefault("tasks", {})
            task_entry = tasks_map.get(task.task_id)
            if not isinstance(task_entry, dict):
                task_entry = {
                    "drawing_number": task.drawing_number,
                    "part_name": task.part_name,
                    "moved_at": _now_iso(),
                    "files": [],
                }
            manifest_files: List[Dict[str, Any]] = list(task_entry.get("files") or [])
            existing_ex_rels: Set[str] = {
                str(f.get("excluded_rel_path") or "").lower()
                for f in manifest_files
                if isinstance(f, dict)
            }
            manifest_dirty = False

            for key in ordered_keys:
                info = groups[key]
                raw = info["raw"]
                cat = info["category"]
                attrs: List[str] = info["attrs"]
                src_path = Path(raw)

                lex_inside = os.path.normcase(os.path.abspath(raw)).startswith(self._root_prefix_norm)
                if lex_inside and self._has_link_component_in_pkg(src_path):
                    result["errors"].append({"path": raw, "error": "拒绝移动符号链接或联接点"})
                    continue

                try:
                    src_res = src_path.resolve()
                except OSError as exc:
                    result["errors"].append({"path": raw, "error": str(exc)})
                    continue

                if not src_res.is_relative_to(base_res):
                    result["skipped_external"].append(raw)
                    continue

                if _is_link_or_reparse_point(src_path) or self._has_link_component_in_pkg(src_path):
                    result["errors"].append({"path": raw, "error": "拒绝移动符号链接或联接点"})
                    continue

                if src_res.is_relative_to(excluded_res):
                    result["skipped"].append(raw)
                    continue

                # Leave derived cache/preview directories intact
                if cat == "source" and not src_res.is_relative_to(sources_res):
                    result["skipped"].append(raw)
                    continue
                if cat == "artifact" and not (
                    src_res.is_relative_to(parts_res) or src_res.is_relative_to(drawings_res)
                ):
                    result["skipped"].append(raw)
                    continue

                src_res_key = os.path.normcase(str(src_res))
                if key in protected or src_res_key in protected:
                    result["protected"].append(str(src_res))
                    continue

                if not src_res.is_file():
                    result["skipped"].append(raw)
                    continue

                orig_rel = src_res.relative_to(base_res).as_posix()
                if cat == "source":
                    rel_under_sources = src_res.relative_to(sources_res)
                    dst_rel_cand = Path(EXCLUDED_DIR_NAME) / EXCLUDED_SOURCES_SUBDIR / rel_under_sources
                else:
                    dst_rel_cand = Path(EXCLUDED_DIR_NAME) / EXCLUDED_ARTIFACTS_SUBDIR / Path(orig_rel)

                try:
                    dst_cand = _safe_target_in_dir(self.root, dst_rel_cand)
                    dst_path = self._allocate_unique_in_pkg(dst_cand)
                    file_md5, file_size, _mtime = compute_file_md5(src_res)
                    self._safe_move_within_package(src_res, dst_path)
                except (ProjectStoreError, OSError) as exc:
                    result["errors"].append({"path": str(src_res), "error": str(exc)})
                    continue

                dst_rel = dst_path.resolve().relative_to(base_res).as_posix()
                dst_str = str(dst_path.resolve())
                for attr in attrs:
                    setattr(task, attr, dst_str)

                result["moved"].append(
                    {
                        "from": str(src_res),
                        "to": dst_str,
                        "category": cat,
                        "attrs": list(attrs),
                    }
                )
                if dst_rel.lower() not in existing_ex_rels:
                    manifest_files.append(
                        {
                            "category": cat,
                            "attrs": list(attrs),
                            "original_rel_path": orig_rel,
                            "excluded_rel_path": dst_rel,
                            "file_size": file_size,
                            "file_md5": file_md5,
                        }
                    )
                    existing_ex_rels.add(dst_rel.lower())
                    manifest_dirty = True

            if manifest_dirty:
                task_entry["drawing_number"] = task.drawing_number
                task_entry["part_name"] = task.part_name
                task_entry["moved_at"] = _now_iso()
                task_entry["files"] = manifest_files
                tasks_map[task.task_id] = task_entry
                try:
                    self._save_excluded_manifest(manifest)
                except (ProjectStoreError, OSError) as exc:
                    result["errors"].append({"path": str(self.excluded_manifest_path), "error": str(exc)})

            if result["errors"]:
                result["status"] = "partial" if result["moved"] else "error"
            elif not result["moved"]:
                result["status"] = "skipped"
                if not result["protected"] and not result["skipped_external"]:
                    result["reason"] = "no_files"
            return result

    def restore_task_from_excluded(
        self,
        task: TaskRecord,
        all_tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Restore a task's files from `98_非零件与屏蔽图纸_Excluded` back to original package paths."""
        del all_tasks  # Reserved for API symmetry with move_task_to_excluded
        result: Dict[str, Any] = {
            "status": "ok",
            "reason": "",
            "task_id": task.task_id,
            "restored": [],
            "skipped": [],
            "collisions": [],
            "protected": [],
            "errors": [],
        }
        if not self.is_package_mode():
            result["status"] = "skipped"
            result["reason"] = "not_package_mode"
            return result

        with self._file_io_lock:
            base_res = self.root.resolve()
            excluded_res = self.excluded_dir.resolve()
            manifest = self._load_excluded_manifest()
            tasks_map: Dict[str, Any] = manifest.setdefault("tasks", {})
            task_entry = tasks_map.get(task.task_id)
            manifest_files: List[Dict[str, Any]] = (
                [dict(f) for f in (task_entry.get("files") or []) if isinstance(f, dict)]
                if isinstance(task_entry, dict)
                else []
            )

            # Collect fallback entries for any task path currently pointing inside excluded_dir
            known_ex_rels: Set[str] = {
                str(f.get("excluded_rel_path") or "").replace("\\", "/").lower()
                for f in manifest_files
            }
            fallback_by_rel: Dict[str, Dict[str, Any]] = {}
            for attr, cat in (
                *((a, "source") for a in _EXCLUDED_SOURCE_ATTRS),
                *((a, "artifact") for a in _EXCLUDED_ARTIFACT_ATTRS),
            ):
                raw = (getattr(task, attr, "") or "").strip()
                if not raw:
                    continue
                try:
                    p_res = Path(raw).resolve()
                except OSError:
                    continue
                if not p_res.is_relative_to(excluded_res):
                    continue
                ex_rel = p_res.relative_to(base_res).as_posix()
                ex_key = ex_rel.lower()
                if ex_key in known_ex_rels:
                    continue
                orig_rel = self._derive_original_rel_from_excluded(ex_rel)
                if not orig_rel:
                    result["skipped"].append(raw)
                    continue
                if ex_key not in fallback_by_rel:
                    fallback_by_rel[ex_key] = {
                        "category": cat,
                        "attrs": [attr],
                        "original_rel_path": orig_rel,
                        "excluded_rel_path": ex_rel,
                    }
                elif attr not in fallback_by_rel[ex_key]["attrs"]:
                    fallback_by_rel[ex_key]["attrs"].append(attr)

            all_entries = manifest_files + list(fallback_by_rel.values())
            if not all_entries:
                result["status"] = "skipped"
                result["reason"] = "no_entries"
                return result

            remaining_manifest_files: List[Dict[str, Any]] = []
            manifest_dirty = False

            for entry in all_entries:
                ex_rel = str(entry.get("excluded_rel_path") or "").strip().replace("\\", "/")
                orig_rel = str(entry.get("original_rel_path") or "").strip().replace("\\", "/")
                cat = str(entry.get("category") or "artifact")
                raw_attrs = [str(a) for a in (entry.get("attrs") or []) if isinstance(a, str)]
                attrs = [a for a in raw_attrs if a in _ALLOWED_EXCLUDED_RESTORE_ATTRS]
                is_from_manifest = ex_rel.lower() in known_ex_rels

                if not ex_rel or not orig_rel:
                    continue

                if raw_attrs and not attrs:
                    result["errors"].append({"path": orig_rel, "error": "拒绝非法或不受允许的任务字段名"})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                orig_parts = Path(orig_rel).parts
                allowed_top = (
                    (SOURCES_DIR_NAME.lower(),)
                    if cat == "source"
                    else (PARTS_DIR_NAME.lower(), DRAWINGS_DIR_NAME.lower())
                )
                if (
                    len(orig_parts) < 2
                    or any(p in ("", ".", "..") for p in orig_parts)
                    or any(p.lower() in _FORBIDDEN_INTERNAL_FILENAMES for p in orig_parts)
                    or orig_parts[0].lower() not in allowed_top
                ):
                    result["errors"].append(
                        {"path": orig_rel, "error": f"非法还原目标路径（不在允许目录 {allowed_top} 内或命中受保护文件名）"}
                    )
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                try:
                    src_path = _safe_target_in_dir(self.root, ex_rel)
                    dst_path = _safe_target_in_dir(self.root, orig_rel)
                except ProjectStoreError as exc:
                    result["errors"].append({"path": ex_rel, "error": str(exc)})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                if not src_path.resolve().is_relative_to(excluded_res):
                    result["errors"].append({"path": ex_rel, "error": "源路径不在屏蔽目录内"})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                if dst_path.resolve().is_relative_to(excluded_res):
                    result["errors"].append({"path": orig_rel, "error": "还原目标不能仍在屏蔽目录内"})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                if self._has_link_component_in_pkg(src_path) or self._has_link_component_in_pkg(dst_path):
                    result["errors"].append({"path": str(src_path), "error": "拒绝通过符号链接或联接点还原"})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                if not src_path.is_file():
                    result["skipped"].append(str(src_path))
                    if is_from_manifest:
                        manifest_dirty = True
                    continue

                if dst_path.exists() or _is_link_or_reparse_point(dst_path):
                    result["collisions"].append(
                        {"from": str(src_path), "to": str(dst_path), "reason": "target_exists"}
                    )
                    result["skipped"].append(str(src_path))
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                try:
                    self._safe_move_within_package(src_path, dst_path)
                except (ProjectStoreError, OSError) as exc:
                    result["errors"].append({"path": str(src_path), "error": str(exc)})
                    if is_from_manifest:
                        remaining_manifest_files.append(entry)
                    continue

                dst_str = str(dst_path.resolve())
                src_norm = _norm_path_key(str(src_path))
                for attr in attrs:
                    cur_val = (getattr(task, attr, "") or "").strip()
                    if not cur_val or _norm_path_key(cur_val) == src_norm:
                        setattr(task, attr, dst_str)

                result["restored"].append(
                    {
                        "from": str(src_path),
                        "to": dst_str,
                        "category": cat,
                        "attrs": list(attrs),
                    }
                )
                if is_from_manifest:
                    manifest_dirty = True

            if manifest_dirty:
                if remaining_manifest_files:
                    task_entry = dict(task_entry or {})
                    task_entry["files"] = remaining_manifest_files
                    tasks_map[task.task_id] = task_entry
                else:
                    tasks_map.pop(task.task_id, None)
                try:
                    self._save_excluded_manifest(manifest)
                except (ProjectStoreError, OSError) as exc:
                    result["errors"].append({"path": str(self.excluded_manifest_path), "error": str(exc)})

            self._prune_empty_excluded_dirs()

            if result["errors"]:
                result["status"] = "partial" if result["restored"] else "error"
            elif result["collisions"]:
                result["status"] = "partial"
            elif not result["restored"]:
                result["status"] = "skipped"
                result["reason"] = "no_entries"
            return result

    def sync_excluded_package_files(
        self,
        tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Reconcile all tasks with `98_非零件与屏蔽图纸_Excluded` (move non-parts, restore reactivated parts)."""
        summary: Dict[str, Any] = {
            "status": "ok",
            "reason": "",
            "moved_count": 0,
            "restored_count": 0,
            "protected_count": 0,
            "collision_count": 0,
            "error_count": 0,
            "moved_tasks": [],
            "restored_tasks": [],
            "protected": [],
            "collisions": [],
            "errors": [],
            "results": [],
        }
        if not self.is_package_mode():
            summary["status"] = "skipped"
            summary["reason"] = "not_package_mode"
            return summary

        manifest_tasks = set((self._load_excluded_manifest().get("tasks") or {}).keys())
        excluded_res = self.excluded_dir.resolve()

        for task in tasks:
            if is_task_non_part(task):
                res = self.move_task_to_excluded(task, tasks)
                if res["moved"] or res["protected"] or res["errors"]:
                    summary["results"].append(res)
                if res["moved"]:
                    summary["moved_count"] += len(res["moved"])
                    summary["moved_tasks"].append(task.task_id)
                if res["protected"]:
                    summary["protected_count"] += len(res["protected"])
                    summary["protected"].extend(res["protected"])
                if res["errors"]:
                    summary["error_count"] += len(res["errors"])
                    summary["errors"].extend(res["errors"])
            else:
                has_excluded_ref = task.task_id in manifest_tasks
                if not has_excluded_ref:
                    for attr in (*_EXCLUDED_SOURCE_ATTRS, *_EXCLUDED_ARTIFACT_ATTRS):
                        raw = (getattr(task, attr, "") or "").strip()
                        if not raw:
                            continue
                        try:
                            if Path(raw).resolve().is_relative_to(excluded_res):
                                has_excluded_ref = True
                                break
                        except OSError:
                            continue
                if has_excluded_ref:
                    res = self.restore_task_from_excluded(task, tasks)
                    if res["restored"] or res["collisions"] or res["errors"]:
                        summary["results"].append(res)
                    if res["restored"]:
                        summary["restored_count"] += len(res["restored"])
                        summary["restored_tasks"].append(task.task_id)
                    if res["collisions"]:
                        summary["collision_count"] += len(res["collisions"])
                        summary["collisions"].extend(res["collisions"])
                    if res["errors"]:
                        summary["error_count"] += len(res["errors"])
                        summary["errors"].extend(res["errors"])

        if summary["error_count"] or summary["collision_count"]:
            summary["status"] = "partial" if (summary["moved_count"] or summary["restored_count"]) else "error"
        return summary

    # ------------------------------------------------------------------
    # Synced In-App File & Folder Management (Sources + Parts + Drawings + DB)
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_rel_folder(raw_folder: str, *, allow_root: bool = False) -> str:
        """Validate a POSIX relative folder path inside Sources/Parts/Drawings without traversal or reserved names."""
        raw = str(raw_folder or "")
        if "\x00" in raw:
            raise ProjectStoreError("文件夹名称包含非法空字节。")
        normalized = raw.replace("\\", "/").strip()
        if not normalized or normalized == "/":
            if allow_root:
                return ""
            raise ProjectStoreError("文件夹名称不能为空。")
        if _DRIVE_PREFIX_RE.match(normalized) or normalized.startswith("/"):
            raise ProjectStoreError(f"拒绝使用绝对路径或盘符：{raw_folder}")
        if ":" in normalized:
            raise ProjectStoreError(f"文件夹路径不能包含 ':'：{raw_folder}")
        parts: List[str] = []
        for seg in normalized.split("/"):
            if seg == "":
                continue
            if seg in (".", ".."):
                raise ProjectStoreError(f"文件夹路径不能包含 '.' 或 '..'：{raw_folder}")
            if _UNSAFE_FILENAME_RE.search(seg):
                raise ProjectStoreError(f"文件夹名称包含非法字符：{seg}")
            if seg.endswith(".") or seg.endswith(" "):
                raise ProjectStoreError(f"文件夹名称不能以点或空格结尾：{seg}")
            stem = seg.split(".", 1)[0].strip().upper()
            if seg.upper() in _WINDOWS_RESERVED_NAMES or stem in _WINDOWS_RESERVED_NAMES:
                raise ProjectStoreError(f"文件夹名称不能使用系统保留名：{seg}")
            parts.append(seg)
        if not parts:
            if allow_root:
                return ""
            raise ProjectStoreError("文件夹名称不能为空。")
        return "/".join(parts)

    @staticmethod
    def _validate_new_source_filename(raw_name: str, orig_suffix: str) -> str:
        """Validate a renamed source filename (no path separators, reserved names, or bad chars)."""
        raw = str(raw_name or "")
        if "\x00" in raw:
            raise ProjectStoreError("文件名包含非法空字节。")
        cleaned = raw.strip()
        if not cleaned or cleaned in (".", ".."):
            raise ProjectStoreError("新文件名不能为空。")
        if "/" in cleaned or "\\" in cleaned or ":" in cleaned:
            raise ProjectStoreError("新文件名不能包含路径分隔符或 ':'。")
        if _UNSAFE_FILENAME_RE.search(cleaned):
            raise ProjectStoreError("新文件名包含非法字符。")
        if cleaned.endswith(".") or cleaned.endswith(" "):
            raise ProjectStoreError("新文件名不能以点或空格结尾。")
        if orig_suffix and not Path(cleaned).suffix:
            cleaned = f"{cleaned}{orig_suffix}"
        stem, _ext = os.path.splitext(cleaned)
        if not stem or stem in (".", "..") or stem.endswith(".") or stem.endswith(" "):
            raise ProjectStoreError(f"新文件名无效：{raw_name}")
        if stem.upper() in _WINDOWS_RESERVED_NAMES or cleaned.upper() in _WINDOWS_RESERVED_NAMES:
            raise ProjectStoreError(f"文件名不能使用系统保留名：{raw_name}")
        return cleaned

    @staticmethod
    def _matches_folder_prefix(value: str, folder_rel: str) -> bool:
        val = str(value or "").replace("\\", "/").strip("/")
        target = str(folder_rel or "").replace("\\", "/").strip("/")
        if not val or not target:
            return False
        vl = val.lower()
        tl = target.lower()
        return vl == tl or vl.startswith(tl + "/")

    @staticmethod
    def _replace_folder_prefix(value: str, old_rel: str, new_rel: str) -> str:
        val = str(value or "").replace("\\", "/").strip("/")
        old_clean = str(old_rel or "").replace("\\", "/").strip("/")
        new_clean = str(new_rel or "").replace("\\", "/").strip("/")
        if not val or not old_clean:
            return val
        vl = val.lower()
        ol = old_clean.lower()
        if vl == ol:
            return new_clean
        if vl.startswith(ol + "/"):
            tail = val[len(old_clean) + 1 :]
            return f"{new_clean}/{tail}" if new_clean else tail
        return val

    def _collect_protected_norms_excluding(
        self,
        excluded_task_ids: Set[str],
        all_tasks: Sequence[TaskRecord],
    ) -> Set[str]:
        protected: Set[str] = set()
        for other in all_tasks:
            if other.task_id in excluded_task_ids:
                continue
            for attr in _ALL_TASK_PATH_ATTRS:
                raw = (getattr(other, attr, "") or "").strip()
                if not raw:
                    continue
                protected.add(_norm_path_key(raw))
                try:
                    protected.add(os.path.normcase(str(Path(raw).resolve())))
                except (OSError, ValueError):
                    continue
        return protected

    def _prune_empty_subdirs_under(self, base_dir: Path, start_dirs: Sequence[Path]) -> List[str]:
        """Remove empty subdirectories strictly below `base_dir` without following symlinks."""
        removed: List[str] = []
        removed_keys: Set[str] = set()
        if not base_dir.is_dir() or self._has_link_component_in_pkg(base_dir):
            return removed
        base_res = base_dir.resolve()
        base_key = os.path.normcase(str(base_res))
        unique_starts: List[Path] = []
        seen_starts: Set[str] = set()
        for d in start_dirs:
            try:
                d_res = d.resolve()
            except (OSError, ValueError):
                continue
            dk = os.path.normcase(str(d_res))
            if dk not in seen_starts:
                seen_starts.add(dk)
                unique_starts.append(d_res)
        unique_starts.sort(key=lambda p: len(p.parts), reverse=True)
        for start in unique_starts:
            cur = start
            while True:
                if cur == cur.parent:
                    break
                cur_key = os.path.normcase(str(cur))
                if cur_key == base_key or not cur.is_relative_to(base_res):
                    break
                if cur_key in removed_keys:
                    cur = cur.parent
                    continue
                if self._has_link_component_in_pkg(cur):
                    break
                if not cur.is_dir():
                    cur = cur.parent
                    continue
                try:
                    if any(cur.iterdir()):
                        break
                    cur.rmdir()
                    removed.append(str(cur))
                    removed_keys.add(cur_key)
                except OSError:
                    break
                cur = cur.parent
        return removed

    def _rel_under_dir(self, path_str: str, base_dir: Path) -> Optional[Path]:
        raw = str(path_str or "").strip()
        if not raw:
            return None
        p = Path(raw)
        if self._has_link_component_in_pkg(p):
            return None
        try:
            p_res = p.resolve()
            b_res = base_dir.resolve()
            if p_res.is_relative_to(b_res) and p_res != b_res:
                return p_res.relative_to(b_res)
        except (OSError, ValueError):
            return None
        return None

    def list_source_folders(self, tasks: Sequence[TaskRecord] = ()) -> List[str]:
        """List relative POSIX folders under `00_原始图纸_Sources/` (plus referenced group folders)."""
        found: Dict[str, str] = {}
        if self.sources_dir.is_dir() and not self._has_link_component_in_pkg(self.sources_dir):
            base_res = self.sources_dir.resolve()
            for cur_dir, dirnames, _filenames in os.walk(base_res, followlinks=False):
                cur_p = Path(cur_dir)
                kept: List[str] = []
                for dn in sorted(dirnames):
                    if not dn or dn.startswith("."):
                        continue
                    sub_p = cur_p / dn
                    if _is_link_or_reparse_point(sub_p):
                        continue
                    kept.append(dn)
                    rel = sub_p.relative_to(base_res).as_posix()
                    found.setdefault(rel.lower(), rel)
                dirnames[:] = kept
        for t in tasks:
            src_rel = self._rel_under_dir(t.source_path or t.image_path, self.sources_dir)
            if src_rel is not None and len(src_rel.parts) > 1:
                parent_rel = src_rel.parent.as_posix()
                parts = parent_rel.split("/")
                for idx in range(1, len(parts) + 1):
                    prefix = "/".join(parts[:idx])
                    found.setdefault(prefix.lower(), prefix)
        return sorted(found.values(), key=lambda s: s.lower())

    def create_source_folder(self, rel_folder: str) -> str:
        """Create a validated relative folder inside `00_原始图纸_Sources/` and return its POSIX path."""
        clean = self._validate_rel_folder(rel_folder, allow_root=False)
        with self._file_io_lock:
            target = _safe_target_in_dir(self.sources_dir, clean)
            if self._has_link_component_in_pkg(target.parent) or _is_link_or_reparse_point(target):
                raise ProjectStoreError(f"目标路径包含符号链接或联接点：{clean}")
            if target.exists() and not target.is_dir():
                raise ProjectStoreError(f"同名文件已存在，无法创建文件夹：{clean}")
            target.mkdir(parents=True, exist_ok=True)
            return clean

    def _plan_dir_tree_moves(
        self,
        base_dir: Path,
        old_rel: str,
        new_rel: str,
        protected_norms: Set[str],
        moved_src_keys: Set[str],
        plan: List[Tuple[Path, Path]],
        skipped_shared: List[str],
    ) -> Tuple[List[Path], Optional[str]]:
        """Collect non-shared file moves from `base_dir/old_rel` -> `base_dir/new_rel`."""
        src_dir = _safe_target_in_dir(base_dir, old_rel)
        dst_dir = _safe_target_in_dir(base_dir, new_rel)
        prune_candidates: List[Path] = []
        if not src_dir.exists():
            return prune_candidates, None
        if not src_dir.is_dir():
            return prune_candidates, f"源路径不是文件夹：{src_dir}"
        if self._has_link_component_in_pkg(src_dir):
            return prune_candidates, f"源文件夹含符号链接或联接点：{src_dir}"
        if dst_dir.exists() and not dst_dir.is_dir():
            return prune_candidates, f"目标位置已存在同名文件：{dst_dir}"
        if dst_dir.exists() and self._has_link_component_in_pkg(dst_dir):
            return prune_candidates, f"目标文件夹含符号链接或联接点：{dst_dir}"

        for cur_dir, dirnames, filenames in os.walk(src_dir, followlinks=False):
            cur_p = Path(cur_dir)
            if self._has_link_component_in_pkg(cur_p):
                return prune_candidates, f"源文件夹包含符号链接或联接点：{cur_p}"
            kept_dirs: List[str] = []
            for dn in sorted(dirnames):
                child = cur_p / dn
                if _is_link_or_reparse_point(child):
                    return prune_candidates, f"源文件夹包含符号链接或联接点：{child}"
                kept_dirs.append(dn)
            dirnames[:] = kept_dirs
            prune_candidates.append(cur_p)
            for fn in sorted(filenames):
                fp = cur_p / fn
                if _is_link_or_reparse_point(fp):
                    return prune_candidates, f"拒绝移动符号链接或联接点文件：{fp}"
                fp_res = fp.resolve()
                fk = os.path.normcase(str(fp_res))
                if fk in moved_src_keys:
                    continue
                if fk in protected_norms or _norm_path_key(str(fp)) in protected_norms:
                    skipped_shared.append(str(fp_res))
                    continue
                rel_inside = fp_res.relative_to(src_dir.resolve())
                dst_fp = dst_dir / rel_inside
                if dst_fp.exists() or _is_link_or_reparse_point(dst_fp):
                    return prune_candidates, f"目标文件已存在，无法覆盖：{dst_fp}"
                plan.append((fp_res, dst_fp))
                moved_src_keys.add(fk)
        return prune_candidates, None

    def _execute_move_plan_with_rollback(
        self,
        plan: Sequence[Tuple[Path, Path]],
    ) -> Tuple[List[Tuple[Path, Path]], List[Dict[str, str]]]:
        """Move `(src, dst)` pairs atomically; roll back already-moved pairs on first OS error."""
        completed: List[Tuple[Path, Path]] = []
        errors: List[Dict[str, str]] = []
        for src, dst in plan:
            try:
                self._safe_move_within_package(src, dst)
                completed.append((src, dst))
            except (ProjectStoreError, OSError) as exc:
                errors.append({"path": str(src), "error": str(exc)})
                # Roll back completed moves in reverse order
                for r_src, r_dst in reversed(completed):
                    try:
                        if r_dst.exists() and not r_src.exists():
                            self._safe_move_within_package(r_dst, r_src)
                    except (ProjectStoreError, OSError) as rb_exc:
                        errors.append({"path": str(r_dst), "error": f"回滚失败：{rb_exc}"})
                return [], errors
        return completed, errors

    def rename_or_move_folder(
        self,
        old_rel_folder: str,
        new_rel_folder: str,
        tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Synchronously rename/move a folder across Sources + Parts + Drawings + SQLite DB."""
        old_clean = self._validate_rel_folder(old_rel_folder, allow_root=False)
        new_clean = self._validate_rel_folder(new_rel_folder, allow_root=False)
        old_low = old_clean.lower()
        new_low = new_clean.lower()
        if new_low == old_low or new_low.startswith(old_low + "/"):
            return {
                "status": "error",
                "old_folder": old_clean,
                "new_folder": new_clean,
                "moved_files": 0,
                "updated_tasks": 0,
                "removed_empty_dirs": [],
                "skipped_shared": [],
                "errors": [{"path": new_clean, "error": "不能将文件夹移动到自身或其子目录中"}],
            }

        result: Dict[str, Any] = {
            "status": "ok",
            "old_folder": old_clean,
            "new_folder": new_clean,
            "moved_files": 0,
            "updated_tasks": 0,
            "removed_empty_dirs": [],
            "skipped_shared": [],
            "errors": [],
        }

        with self._file_io_lock:
            # Reject colliding with an existing non-empty folder in Sources
            dst_src_dir = _safe_target_in_dir(self.sources_dir, new_clean)
            if dst_src_dir.exists():
                if not dst_src_dir.is_dir():
                    result["status"] = "error"
                    result["errors"].append({"path": str(dst_src_dir), "error": "目标位置已存在同名文件"})
                    return result
                try:
                    if any(dst_src_dir.iterdir()):
                        result["status"] = "error"
                        result["errors"].append(
                            {"path": new_clean, "error": f"目标文件夹已存在且非空：{new_clean}"}
                        )
                        return result
                except OSError as exc:
                    result["status"] = "error"
                    result["errors"].append({"path": str(dst_src_dir), "error": str(exc)})
                    return result

            affected_tasks: List[TaskRecord] = []
            affected_ids: Set[str] = set()
            for t in tasks:
                in_src = False
                for s_attr in _EXCLUDED_SOURCE_ATTRS:
                    rel_s = self._rel_under_dir(getattr(t, s_attr, ""), self.sources_dir)
                    if rel_s is not None and self._matches_folder_prefix(rel_s.parent.as_posix(), old_clean):
                        in_src = True
                        break
                grp_match = self._matches_folder_prefix(t.source_group, old_clean) or self._matches_folder_prefix(
                    t.custom_group, old_clean
                )
                if in_src or grp_match:
                    affected_tasks.append(t)
                    affected_ids.add(t.task_id)

            protected = self._collect_protected_norms_excluding(affected_ids, tasks)
            plan: List[Tuple[Path, Path]] = []
            moved_src_keys: Set[str] = set()
            skipped_shared: List[str] = []
            prune_by_base: Dict[Path, List[Path]] = {
                self.sources_dir: [],
                self.parts_dir: [],
                self.drawings_dir: [],
            }

            # 1. Plan directory-tree moves across Sources, Parts, and Drawings
            for base_dir in (self.sources_dir, self.parts_dir, self.drawings_dir):
                p_dirs, err = self._plan_dir_tree_moves(
                    base_dir,
                    old_clean,
                    new_clean,
                    protected,
                    moved_src_keys,
                    plan,
                    skipped_shared,
                )
                prune_by_base[base_dir].extend(p_dirs)
                if err:
                    result["status"] = "error"
                    result["errors"].append({"path": str(base_dir / old_clean), "error": err})
                    return result

            # 2. Plan affected task artifact moves (even if previously flat in Parts/Drawings!)
            target_part_dir = _safe_target_in_dir(self.parts_dir, new_clean)
            target_drw_dir = _safe_target_in_dir(self.drawings_dir, new_clean)
            task_attr_targets: List[Tuple[str, Path, Path]] = [
                ("part_path", self.parts_dir, target_part_dir),
                ("step_path", self.parts_dir, target_part_dir),
                ("drawing_path", self.drawings_dir, target_drw_dir),
                ("pdf_path", self.drawings_dir, target_drw_dir),
                ("dwg_path", self.drawings_dir, target_drw_dir),
            ]
            planned_dst_keys: Set[str] = {os.path.normcase(os.path.abspath(str(d))) for _s, d in plan}

            for t in affected_tasks:
                for attr, base_dir, dst_root in task_attr_targets:
                    raw = (getattr(t, attr, "") or "").strip()
                    if not raw:
                        continue
                    rel_under = self._rel_under_dir(raw, base_dir)
                    if rel_under is None:
                        continue
                    fp = Path(raw)
                    if not fp.is_file():
                        continue
                    fp_res = fp.resolve()
                    fk = os.path.normcase(str(fp_res))
                    if fk in moved_src_keys:
                        continue
                    if fk in protected or _norm_path_key(raw) in protected:
                        skipped_shared.append(str(fp_res))
                        continue
                    dst_cand = dst_root / fp_res.name
                    dst_key = os.path.normcase(os.path.abspath(str(dst_cand)))
                    if dst_cand.exists() or dst_key in planned_dst_keys or _is_link_or_reparse_point(dst_cand):
                        dst_cand = self._allocate_unique_in_pkg(dst_cand)
                        dst_key = os.path.normcase(os.path.abspath(str(dst_cand)))
                    plan.append((fp_res, dst_cand))
                    moved_src_keys.add(fk)
                    planned_dst_keys.add(dst_key)
                    prune_by_base[base_dir].append(fp_res.parent)

            completed, errors = self._execute_move_plan_with_rollback(plan)
            if errors:
                result["status"] = "error" if not completed else "partial"
                result["errors"] = errors
                result["skipped_shared"] = skipped_shared
                return result

            move_map: Dict[str, str] = {}
            for src_p, dst_p in completed:
                dst_str = str(dst_p.resolve())
                move_map[os.path.normcase(str(src_p))] = dst_str
                move_map[_norm_path_key(str(src_p))] = dst_str

            # Snapshot mutated task fields in case DB save fails
            snapshots: List[Tuple[TaskRecord, Dict[str, str]]] = []
            for t in affected_tasks:
                snap = {attr: getattr(t, attr) for attr in _ALL_TASK_PATH_ATTRS}
                snap["source_group"] = t.source_group
                snap["custom_group"] = t.custom_group
                snapshots.append((t, snap))

                old_sg = t.source_group
                if self._matches_folder_prefix(old_sg, old_clean):
                    t.source_group = self._replace_folder_prefix(old_sg, old_clean, new_clean)
                if self._matches_folder_prefix(t.custom_group, old_clean):
                    t.custom_group = self._replace_folder_prefix(t.custom_group, old_clean, new_clean)
                elif not (t.custom_group or "").strip() and self._matches_folder_prefix(old_sg, old_clean):
                    t.custom_group = t.source_group

                for attr in _ALL_TASK_PATH_ATTRS:
                    raw = (getattr(t, attr, "") or "").strip()
                    if not raw:
                        continue
                    mapped = move_map.get(_norm_path_key(raw))
                    if mapped:
                        setattr(t, attr, mapped)

            # Also update any non-affected task? Protected files were never moved.
            # Prune emptied subdirectories strictly under Sources/Parts/Drawings
            removed_empty: List[str] = []
            for base_dir, p_list in prune_by_base.items():
                removed_empty.extend(self._prune_empty_subdirs_under(base_dir, p_list))

            # Ensure empty target source folder exists even if old source folder was empty
            old_src_dir = _safe_target_in_dir(self.sources_dir, old_clean)
            if not dst_src_dir.exists() and (not old_src_dir.exists() or any(True for _ in completed)):
                try:
                    dst_src_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            if old_src_dir.is_dir():
                removed_empty.extend(self._prune_empty_subdirs_under(self.sources_dir, [old_src_dir]))

            try:
                self.save_tasks(tasks)
            except (ProjectStoreError, OSError) as exc:
                for t, snap in snapshots:
                    for k, v in snap.items():
                        setattr(t, k, v)
                for r_src, r_dst in reversed(completed):
                    try:
                        if r_dst.exists() and not r_src.exists():
                            self._safe_move_within_package(r_dst, r_src)
                    except (ProjectStoreError, OSError):
                        pass
                result["status"] = "error"
                result["errors"].append({"path": str(self.db_path), "error": str(exc)})
                return result

            result["moved_files"] = len(completed)
            result["updated_tasks"] = len(affected_tasks)
            result["removed_empty_dirs"] = removed_empty
            result["skipped_shared"] = skipped_shared
            return result

    def move_tasks_to_folder(
        self,
        target_tasks: Sequence[TaskRecord],
        target_rel_folder: str,
        all_tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Move `target_tasks` synchronously across Sources + Parts + Drawings + DB."""
        target_clean = self._validate_rel_folder(target_rel_folder, allow_root=True)
        result: Dict[str, Any] = {
            "status": "ok",
            "target_folder": target_clean,
            "moved_files": 0,
            "updated_tasks": 0,
            "removed_empty_dirs": [],
            "skipped_shared": [],
            "errors": [],
        }
        if not target_tasks:
            return result

        with self._file_io_lock:
            target_ids = {t.task_id for t in target_tasks}
            protected = self._collect_protected_norms_excluding(target_ids, all_tasks)
            src_dest_dir = (
                self.sources_dir if not target_clean else _safe_target_in_dir(self.sources_dir, target_clean)
            )
            part_dest_dir = (
                self.parts_dir if not target_clean else _safe_target_in_dir(self.parts_dir, target_clean)
            )
            drw_dest_dir = (
                self.drawings_dir if not target_clean else _safe_target_in_dir(self.drawings_dir, target_clean)
            )
            for d in (src_dest_dir, part_dest_dir, drw_dest_dir):
                if self._has_link_component_in_pkg(d):
                    result["status"] = "error"
                    result["errors"].append({"path": str(d), "error": "目标目录包含符号链接或联接点"})
                    return result

            attr_specs: List[Tuple[str, Path, Path]] = [
                *((a, self.sources_dir, src_dest_dir) for a in _EXCLUDED_SOURCE_ATTRS),
                ("part_path", self.parts_dir, part_dest_dir),
                ("step_path", self.parts_dir, part_dest_dir),
                ("drawing_path", self.drawings_dir, drw_dest_dir),
                ("pdf_path", self.drawings_dir, drw_dest_dir),
                ("dwg_path", self.drawings_dir, drw_dest_dir),
            ]
            plan: List[Tuple[Path, Path]] = []
            planned_src_keys: Set[str] = set()
            planned_dst_keys: Set[str] = set()
            skipped_shared: List[str] = []
            prune_by_base: Dict[Path, List[Path]] = {
                self.sources_dir: [],
                self.parts_dir: [],
                self.drawings_dir: [],
            }

            for t in target_tasks:
                for attr, base_dir, dst_root in attr_specs:
                    raw = (getattr(t, attr, "") or "").strip()
                    if not raw:
                        continue
                    rel_under = self._rel_under_dir(raw, base_dir)
                    if rel_under is None:
                        continue
                    fp = Path(raw)
                    if not fp.is_file():
                        continue
                    fp_res = fp.resolve()
                    fk = os.path.normcase(str(fp_res))
                    if fk in planned_src_keys:
                        continue
                    if fk in protected or _norm_path_key(raw) in protected:
                        skipped_shared.append(str(fp_res))
                        continue
                    if os.path.normcase(str(fp_res.parent)) == os.path.normcase(str(dst_root.resolve())):
                        continue
                    dst_cand = dst_root / fp_res.name
                    dst_key = os.path.normcase(os.path.abspath(str(dst_cand)))
                    if dst_cand.exists() or dst_key in planned_dst_keys or _is_link_or_reparse_point(dst_cand):
                        dst_cand = self._allocate_unique_in_pkg(dst_cand)
                        dst_key = os.path.normcase(os.path.abspath(str(dst_cand)))
                    plan.append((fp_res, dst_cand))
                    planned_src_keys.add(fk)
                    planned_dst_keys.add(dst_key)
                    prune_by_base[base_dir].append(fp_res.parent)

            completed, errors = self._execute_move_plan_with_rollback(plan)
            if errors:
                result["status"] = "error" if not completed else "partial"
                result["errors"] = errors
                result["skipped_shared"] = skipped_shared
                return result

            move_map: Dict[str, str] = {}
            for src_p, dst_p in completed:
                dst_str = str(dst_p.resolve())
                move_map[os.path.normcase(str(src_p))] = dst_str
                move_map[_norm_path_key(str(src_p))] = dst_str

            snapshots: List[Tuple[TaskRecord, Dict[str, str]]] = []
            for t in target_tasks:
                snap = {attr: getattr(t, attr) for attr in _ALL_TASK_PATH_ATTRS}
                snap["source_group"] = t.source_group
                snap["custom_group"] = t.custom_group
                snapshots.append((t, snap))

                old_sg = (t.source_group or "").strip()
                t.source_group = target_clean
                old_cg = (t.custom_group or "").strip()
                if not old_cg or old_cg.lower() == old_sg.lower():
                    t.custom_group = target_clean

                for attr in _ALL_TASK_PATH_ATTRS:
                    raw = (getattr(t, attr, "") or "").strip()
                    if not raw:
                        continue
                    mapped = move_map.get(_norm_path_key(raw))
                    if mapped:
                        setattr(t, attr, mapped)

            removed_empty: List[str] = []
            for base_dir, p_list in prune_by_base.items():
                removed_empty.extend(self._prune_empty_subdirs_under(base_dir, p_list))

            if target_clean:
                src_dest_dir.mkdir(parents=True, exist_ok=True)

            try:
                self.save_tasks(all_tasks)
            except (ProjectStoreError, OSError) as exc:
                for t, snap in snapshots:
                    for k, v in snap.items():
                        setattr(t, k, v)
                for r_src, r_dst in reversed(completed):
                    try:
                        if r_dst.exists() and not r_src.exists():
                            self._safe_move_within_package(r_dst, r_src)
                    except (ProjectStoreError, OSError):
                        pass
                result["status"] = "error"
                result["errors"].append({"path": str(self.db_path), "error": str(exc)})
                return result

            result["moved_files"] = len(completed)
            result["updated_tasks"] = len(target_tasks)
            result["removed_empty_dirs"] = removed_empty
            result["skipped_shared"] = skipped_shared
            return result

    def rename_task_source_file(
        self,
        task: TaskRecord,
        new_filename: str,
        all_tasks: Sequence[TaskRecord],
        *,
        update_drawing_number: bool = True,
    ) -> Dict[str, Any]:
        """Rename a task's source file inside `00_原始图纸_Sources/` and update SQLite DB."""
        result: Dict[str, Any] = {
            "status": "error",
            "old_path": "",
            "new_path": "",
            "new_filename": "",
            "drawing_number": task.drawing_number,
            "errors": [],
        }
        src_raw = (task.source_path or task.image_path or "").strip()
        if not src_raw:
            result["errors"].append({"path": "", "error": "任务缺少源图纸路径"})
            return result

        with self._file_io_lock:
            rel_under = self._rel_under_dir(src_raw, self.sources_dir)
            if rel_under is None:
                result["errors"].append({"path": src_raw, "error": "原图不在项目包 00_原始图纸_Sources 内或含符号链接"})
                return result
            src_path = Path(src_raw).resolve()
            if not src_path.is_file():
                result["errors"].append({"path": src_raw, "error": "源图纸文件不存在"})
                return result

            protected = self._collect_protected_norms_excluding({task.task_id}, all_tasks)
            src_key = os.path.normcase(str(src_path))
            if src_key in protected or _norm_path_key(src_raw) in protected:
                result["errors"].append({"path": src_raw, "error": "该原图正被其他任务引用，不能直接重命名"})
                return result

            try:
                safe_name = self._validate_new_source_filename(new_filename, src_path.suffix)
            except ProjectStoreError as exc:
                result["errors"].append({"path": new_filename, "error": str(exc)})
                return result

            dst_path = src_path.parent / safe_name
            if dst_path.name == src_path.name and os.path.normcase(str(dst_path.parent)) == os.path.normcase(str(src_path.parent)):
                result["status"] = "ok"
                result["old_path"] = str(src_path)
                result["new_path"] = str(src_path)
                result["new_filename"] = src_path.name
                return result

            # Allow case-only rename on case-insensitive filesystems (Windows/macOS APFS),
            # while rejecting collisions with distinct files, hardlinks, or symlinks.
            if _is_link_or_reparse_point(dst_path):
                result["errors"].append({"path": str(dst_path), "error": f"同目录已存在同名文件：{safe_name}"})
                return result
            if dst_path.exists() and not self._is_case_only_same_entry(src_path, dst_path):
                result["errors"].append({"path": str(dst_path), "error": f"同目录已存在同名文件：{safe_name}"})
                return result

            try:
                self._safe_move_within_package(src_path, dst_path)
            except (ProjectStoreError, OSError) as exc:
                result["errors"].append({"path": str(src_path), "error": str(exc)})
                return result

            dst_str = str(dst_path.parent.resolve() / safe_name)
            old_norms = {_norm_path_key(str(src_path)), _norm_path_key(src_raw)}
            snap = {
                "source_path": task.source_path,
                "image_path": task.image_path,
                "dxf_path": task.dxf_path,
                "drawing_number": task.drawing_number,
            }
            if (task.source_path or "").strip() and _norm_path_key(task.source_path) in old_norms:
                task.source_path = dst_str
            if (task.image_path or "").strip() and _norm_path_key(task.image_path) in old_norms:
                task.image_path = dst_str
            if (task.dxf_path or "").strip() and _norm_path_key(task.dxf_path) in old_norms:
                task.dxf_path = dst_str
            if update_drawing_number:
                guessed = guess_drawing_no_from_filename(safe_name)
                if guessed:
                    task.drawing_number = guessed

            try:
                self.save_tasks(all_tasks)
            except (ProjectStoreError, OSError) as exc:
                for k, v in snap.items():
                    setattr(task, k, v)
                try:
                    self._safe_move_within_package(dst_path, src_path)
                except (ProjectStoreError, OSError):
                    pass
                result["errors"].append({"path": str(self.db_path), "error": str(exc)})
                return result

            result["status"] = "ok"
            result["old_path"] = str(src_path)
            result["new_path"] = dst_str
            result["new_filename"] = safe_name
            result["drawing_number"] = task.drawing_number
            return result

    def _move_items_into_trash_batch(
        self,
        *,
        target_tasks: Sequence[TaskRecord],
        extra_files: Sequence[Tuple[Path, str]],
        all_tasks: Sequence[TaskRecord],
        reason: str,
        prune_candidates_by_base: Dict[Path, List[Path]],
    ) -> Dict[str, Any]:
        from .dedup import (
            QuarantineFileEntry,
            _QUARANTINE_MODELS_SUBDIR,
            _QUARANTINE_SOURCES_SUBDIR,
            _allocate_unique_dest,
            _new_batch_dir_path,
            _prune_empty_dirs,
            _safe_move_file,
            _sanitize_path_segment,
            _write_quarantine_manifest,
        )

        result: Dict[str, Any] = {
            "status": "ok",
            "batch_dir": "",
            "manifest_path": "",
            "moved_count": 0,
            "removed_task_ids": [],
            "removed_empty_dirs": [],
            "skipped_shared": [],
            "errors": [],
            "remaining_tasks": list(all_tasks),
        }
        target_ids = {t.task_id for t in target_tasks}
        protected = self._collect_protected_norms_excluding(target_ids, all_tasks)
        trash_root = self.trash_dir.resolve()
        batch_dir = _new_batch_dir_path(trash_root)

        entries: List[QuarantineFileEntry] = []
        moved_keys: Set[str] = set()
        skipped_shared: List[str] = []
        errors: List[Dict[str, str]] = []
        removable_ids: List[str] = []
        task_snapshots: List[Dict[str, Any]] = []

        def _trash_one(fp: Path, category: str, subdir_name: str, hint: str, t_obj: Optional[TaskRecord]) -> bool:
            if self._has_link_component_in_pkg(fp):
                errors.append({"path": str(fp), "error": "拒绝移动符号链接或联接点"})
                return False
            try:
                fp_res = fp.resolve()
            except (OSError, ValueError) as exc:
                errors.append({"path": str(fp), "error": str(exc)})
                return False
            fk = os.path.normcase(str(fp_res))
            if fk in moved_keys:
                return True
            if fk in protected or _norm_path_key(str(fp)) in protected:
                skipped_shared.append(str(fp_res))
                return True
            if not fp_res.is_file():
                return True
            try:
                md5_h, sz, _mt = compute_file_md5(fp_res)
                dst_dir = batch_dir / subdir_name / _sanitize_path_segment(hint, fallback="group")
                dst_path = _allocate_unique_dest(dst_dir, fp_res.name)
                _safe_move_file(fp_res, dst_path)
            except (PermissionError, OSError) as exc:
                errors.append({"path": str(fp_res), "error": str(exc)})
                return False
            entries.append(
                QuarantineFileEntry(
                    category=category,  # type: ignore[arg-type]
                    original_path=str(fp_res),
                    quarantined_path=str(dst_path.resolve()),
                    file_size=sz,
                    file_md5=md5_h,
                    task_id=t_obj.task_id if t_obj is not None else "",
                    drawing_number=(t_obj.drawing_number or "").strip() if t_obj is not None else "",
                    group_id=reason,
                )
            )
            moved_keys.add(fk)
            return True

        for t in target_tasks:
            t_ok = True
            hint = t.effective_group() or t.drawing_number or "items"
            for attr in _EXCLUDED_SOURCE_ATTRS:
                raw = (getattr(t, attr, "") or "").strip()
                if not raw:
                    continue
                rel = self._rel_under_dir(raw, self.sources_dir)
                if rel is None:
                    continue
                fp = Path(raw)
                if fp.is_file():
                    prune_candidates_by_base.setdefault(self.sources_dir, []).append(fp.resolve().parent)
                    if not _trash_one(fp, "source_drawing", _QUARANTINE_SOURCES_SUBDIR, hint, t):
                        t_ok = False
            for attr, base_dir in (
                ("part_path", self.parts_dir),
                ("step_path", self.parts_dir),
                ("drawing_path", self.drawings_dir),
                ("pdf_path", self.drawings_dir),
                ("dwg_path", self.drawings_dir),
            ):
                raw = (getattr(t, attr, "") or "").strip()
                if not raw:
                    continue
                rel = self._rel_under_dir(raw, base_dir)
                if rel is None:
                    continue
                fp = Path(raw)
                if fp.is_file():
                    prune_candidates_by_base.setdefault(base_dir, []).append(fp.resolve().parent)
                    if not _trash_one(fp, "model_3d_or_drawing", _QUARANTINE_MODELS_SUBDIR, hint, t):
                        t_ok = False
            if t_ok:
                removable_ids.append(t.task_id)
                task_snapshots.append(t.model_dump())

        for fp, category in extra_files:
            subdir_name = (
                _QUARANTINE_SOURCES_SUBDIR if category == "source_drawing" else _QUARANTINE_MODELS_SUBDIR
            )
            hint = fp.parent.name or "folder"
            _trash_one(fp, category, subdir_name, hint, None)

        removed_empty: List[str] = []
        for base_dir, p_list in prune_candidates_by_base.items():
            removed_empty.extend(self._prune_empty_subdirs_under(base_dir, p_list))

        if entries or removed_empty:
            manifest_path = _write_quarantine_manifest(
                batch_dir,
                trash_root,
                entries,
                active_package_root=self.root,
                reason=reason,
                removed_empty_dirs=removed_empty,
                task_snapshots=task_snapshots,
            )
            result["batch_dir"] = str(batch_dir.resolve())
            result["manifest_path"] = str(manifest_path.resolve())
        else:
            _prune_empty_dirs(batch_dir, remove_root_if_empty=True)

        rem_set = set(removable_ids)
        remaining_tasks = [x for x in all_tasks if x.task_id not in rem_set]
        if rem_set:
            try:
                self.save_tasks(remaining_tasks)
            except (ProjectStoreError, OSError) as exc:
                errors.append({"path": str(self.db_path), "error": str(exc)})
                # Roll back moved files, recreated empty directories, and batch manifest/dir.
                if result["batch_dir"]:
                    from .dedup import restore_quarantine_batch

                    try:
                        rb_rep = restore_quarantine_batch(result["batch_dir"], allowed_root=self.root)
                        for rb_p, rb_msg in rb_rep.failed:
                            errors.append({"path": rb_p, "error": f"回滚失败：{rb_msg}"})
                    except Exception as rb_exc:
                        errors.append({"path": result["batch_dir"], "error": f"回滚失败：{rb_exc}"})
                result["batch_dir"] = ""
                result["manifest_path"] = ""
                result["moved_count"] = 0
                result["removed_task_ids"] = []
                result["removed_empty_dirs"] = []
                result["skipped_shared"] = skipped_shared
                result["errors"] = errors
                result["remaining_tasks"] = list(all_tasks)
                result["status"] = "error"
                return result

        result["moved_count"] = len(entries)
        result["removed_task_ids"] = removable_ids
        result["removed_empty_dirs"] = removed_empty
        result["skipped_shared"] = skipped_shared
        result["errors"] = errors
        result["remaining_tasks"] = remaining_tasks
        if errors:
            result["status"] = "partial" if (entries or removable_ids) else "error"
        return result

    def move_tasks_to_trash(
        self,
        target_tasks: Sequence[TaskRecord],
        all_tasks: Sequence[TaskRecord],
        *,
        reason: str = "manual_delete",
    ) -> Dict[str, Any]:
        """Move `target_tasks`'s package files into `99_回收站_Trash/` with task snapshots and prune empty dirs."""
        if not target_tasks:
            return {
                "status": "ok",
                "batch_dir": "",
                "manifest_path": "",
                "moved_count": 0,
                "removed_task_ids": [],
                "removed_empty_dirs": [],
                "skipped_shared": [],
                "errors": [],
                "remaining_tasks": list(all_tasks),
            }
        with self._file_io_lock:
            return self._move_items_into_trash_batch(
                target_tasks=target_tasks,
                extra_files=(),
                all_tasks=all_tasks,
                reason=reason,
                prune_candidates_by_base={},
            )

    def move_folder_to_trash(
        self,
        rel_folder: str,
        all_tasks: Sequence[TaskRecord],
    ) -> Dict[str, Any]:
        """Move a folder and its tasks across Sources + Parts + Drawings into `99_回收站_Trash/`."""
        clean = self._validate_rel_folder(rel_folder, allow_root=False)
        with self._file_io_lock:
            target_tasks: List[TaskRecord] = []
            for t in all_tasks:
                rel_s = self._rel_under_dir(t.source_path or t.image_path, self.sources_dir)
                in_src = rel_s is not None and self._matches_folder_prefix(rel_s.parent.as_posix(), clean)
                if in_src or self._matches_folder_prefix(t.source_group, clean):
                    target_tasks.append(t)

            extra_files: List[Tuple[Path, str]] = []
            prune_map: Dict[Path, List[Path]] = {}
            for base_dir, category in (
                (self.sources_dir, "source_drawing"),
                (self.parts_dir, "model_3d_or_drawing"),
                (self.drawings_dir, "model_3d_or_drawing"),
            ):
                folder_p = _safe_target_in_dir(base_dir, clean)
                if not folder_p.is_dir() or self._has_link_component_in_pkg(folder_p):
                    continue
                prune_map.setdefault(base_dir, []).append(folder_p)
                for cur_dir, dirnames, filenames in os.walk(folder_p, followlinks=False):
                    cur_p = Path(cur_dir)
                    if self._has_link_component_in_pkg(cur_p):
                        continue
                    dirnames[:] = [dn for dn in sorted(dirnames) if not _is_link_or_reparse_point(cur_p / dn)]
                    prune_map[base_dir].append(cur_p)
                    for fn in sorted(filenames):
                        fp = cur_p / fn
                        if not _is_link_or_reparse_point(fp):
                            extra_files.append((fp, category))

            return self._move_items_into_trash_batch(
                target_tasks=target_tasks,
                extra_files=extra_files,
                all_tasks=all_tasks,
                reason=f"trash_folder:{clean}",
                prune_candidates_by_base=prune_map,
            )

    def restore_trash_batch_into_package(
        self,
        batch_dir: Path | str,
        all_tasks: List[TaskRecord],
    ) -> Dict[str, Any]:
        """Restore files, recreated dirs, and `task_snapshots` from a Trash/Quarantine batch into this package."""
        from .dedup import _find_batch_manifest, restore_quarantine_batch

        raw_batch = str(batch_dir or "").strip()
        if not raw_batch or "\x00" in raw_batch:
            return {
                "status": "error",
                "batch_dir": raw_batch,
                "restored_files": 0,
                "restored_tasks": 0,
                "skipped_conflict": [],
                "skipped_missing": [],
                "failed": [(raw_batch, "批次路径无效")],
                "errors": ["批次路径无效"],
                "summary": "批次路径无效",
            }

        with self._file_io_lock:
            b_cand = Path(raw_batch)
            if (
                not b_cand.is_absolute()
                or ".." in b_cand.parts
                or _is_link_or_reparse_point(b_cand)
                or not b_cand.is_dir()
            ):
                msg = f"拒绝还原无效或含符号链接的批次目录：{raw_batch}"
                return {
                    "status": "error",
                    "batch_dir": raw_batch,
                    "restored_files": 0,
                    "restored_tasks": 0,
                    "skipped_conflict": [],
                    "skipped_missing": [],
                    "failed": [(raw_batch, msg)],
                    "errors": [msg],
                    "summary": msg,
                }

            b_res = b_cand.resolve()
            allowed_parents: List[Path] = []
            for p_dir in (self.trash_dir, self.quarantine_dir):
                if not _is_link_or_reparse_point(p_dir):
                    allowed_parents.append(p_dir.resolve())
            if not any(b_res.parent == ap and not self._has_link_component_in_pkg(b_res) for ap in allowed_parents):
                msg = f"安全拒绝：批次目录不在当前项目包回收站或隔离区一级目录内：{b_res}"
                return {
                    "status": "error",
                    "batch_dir": str(b_res),
                    "restored_files": 0,
                    "restored_tasks": 0,
                    "skipped_conflict": [],
                    "skipped_missing": [],
                    "failed": [(str(b_res), msg)],
                    "errors": [msg],
                    "summary": msg,
                }

            snapshots: List[Dict[str, Any]] = []
            manifest_entries: List[Dict[str, Any]] = []
            mf = _find_batch_manifest(b_res)
            if mf is not None:
                try:
                    raw = json.loads(mf.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        if isinstance(raw.get("task_snapshots"), list):
                            snapshots = [s for s in raw["task_snapshots"] if isinstance(s, dict)]
                        if isinstance(raw.get("entries"), list):
                            manifest_entries = [e for e in raw["entries"] if isinstance(e, dict)]
                except (OSError, ValueError, TypeError):
                    snapshots = []
                    manifest_entries = []

            rep = restore_quarantine_batch(b_res, allowed_root=self.root)
            errors: List[str] = [f"{p}: {msg}" for p, msg in rep.failed]

            # Identify any task_id whose file failed, conflicted, or was missing during restore.
            problem_paths: Set[str] = set()
            for p_str, _msg in rep.failed:
                if p_str:
                    problem_paths.add(_norm_path_key(p_str))
            for orig_str, q_str in rep.skipped_conflict:
                if orig_str:
                    problem_paths.add(_norm_path_key(orig_str))
                if q_str:
                    problem_paths.add(_norm_path_key(q_str))
            for m_str in rep.skipped_missing:
                if m_str:
                    problem_paths.add(_norm_path_key(m_str))

            failed_task_ids: Set[str] = set()
            if problem_paths:
                for entry in manifest_entries:
                    tid = str(entry.get("task_id") or "").strip()
                    if not tid:
                        continue
                    orig_k = _norm_path_key(str(entry.get("original_path") or ""))
                    q_k = _norm_path_key(str(entry.get("quarantined_path") or ""))
                    if (orig_k and orig_k in problem_paths) or (q_k and q_k in problem_paths):
                        failed_task_ids.add(tid)

            existing_ids = {t.task_id for t in all_tasks}
            orig_len = len(all_tasks)
            restored_tasks = 0
            for snap in snapshots:
                try:
                    t_rec = TaskRecord.model_validate(snap)
                except (ValidationError, ValueError, TypeError) as exc:
                    errors.append(f"恢复任务记录失败：{exc}")
                    continue
                if t_rec.task_id in existing_ids:
                    continue
                if t_rec.task_id in failed_task_ids:
                    errors.append(f"任务 {t_rec.task_id} 存在未成功还原的文件，已跳过恢复任务记录")
                    continue
                for attr in _ALL_TASK_PATH_ATTRS:
                    raw_p = (getattr(t_rec, attr, "") or "").strip()
                    if raw_p and _is_link_or_reparse_point(raw_p):
                        setattr(t_rec, attr, "")
                all_tasks.append(t_rec)
                existing_ids.add(t_rec.task_id)
                restored_tasks += 1

            if restored_tasks > 0:
                try:
                    self.save_tasks(all_tasks)
                except (ProjectStoreError, OSError) as exc:
                    del all_tasks[orig_len:]
                    restored_tasks = 0
                    errors.append(f"保存恢复后的任务到数据库失败：{exc}")

            status = "ok"
            if errors:
                status = "partial" if (rep.restored_count > 0 or restored_tasks > 0) else "error"
            return {
                "status": status,
                "batch_dir": rep.batch_dir,
                "restored_files": rep.restored_count,
                "restored_tasks": restored_tasks,
                "skipped_conflict": list(rep.skipped_conflict),
                "skipped_missing": list(rep.skipped_missing),
                "failed": list(rep.failed),
                "errors": errors,
                "summary": rep.summary_line(),
            }


# ======================================================================
# Mode 2: Per-Folder Manifest (`.bp2sw_folder.json`)
# ======================================================================
def _task_to_manifest_entry(task: TaskRecord, updated_at: str) -> Dict[str, Any]:
    return {
        "file_md5": task.file_md5,
        "file_size": int(task.file_size or 0),
        "mtime_ns": int(task.file_mtime_ns or 0),
        "drawing_number": task.drawing_number,
        "part_name": task.part_name,
        "material": task.material,
        "bom_qty": task.bom_qty,
        "bom_weight_kg": task.bom_weight_kg,
        "rotation_deg": int(task.rotation_deg or 0),
        "analyze_status": task.analyze_status,
        "sw_status": task.sw_status,
        "qa_status": task.qa_status,
        "spec_json": task.spec_json,
        "custom_script": task.custom_script,
        "calculated_mass_kg": task.calculated_mass_kg,
        "mass_diff_pct": task.mass_diff_pct,
        "part_path": task.part_path,
        "step_path": task.step_path,
        "drawing_path": task.drawing_path,
        "pdf_path": task.pdf_path,
        "dwg_path": task.dwg_path,
        "qa_score": task.qa_score,
        "qa_3d_score": task.qa_3d_score,
        "qa_2d_score": task.qa_2d_score,
        "qa_orig_dim_count": task.qa_orig_dim_count,
        "qa_gen_dim_count": task.qa_gen_dim_count,
        "qa_issues_json": task.qa_issues_json,
        "qa_summary": task.qa_summary,
        "notes": task.notes,
        "custom_group": task.custom_group,
        "tags": list(task.tags),
        "manual_non_part": bool(task.manual_non_part),
        "updated_at": updated_at,
    }


def load_folder_manifest(folder_path: Path | str) -> Optional[Dict[str, Any]]:
    """Load `.bp2sw_folder.json` from `folder_path` if present and valid; return None otherwise."""
    manifest_path = Path(folder_path) / FOLDER_MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("读取目录清单失败 (%s): %s", manifest_path, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        logger.warning("目录清单格式无效，已忽略：%s", manifest_path)
        return None
    return data


def save_folder_manifest(
    folder_path: Path | str,
    tasks_in_folder: Sequence[TaskRecord],
    *,
    output_dir: str = "",
    bom_path: str = "",
    merge_existing: bool = True,
    protect_rich: bool = True,
) -> Tuple[bool, str]:
    """Atomically write `.bp2sw_folder.json` inside `folder_path`; return `(ok, error_msg)`."""
    folder = Path(folder_path)
    if not folder.is_dir():
        return False, f"目录不存在：{folder}"

    now = _now_iso()
    existing = load_folder_manifest(folder) if merge_existing else None
    files_map: Dict[str, Dict[str, Any]] = {}
    eff_output_dir = output_dir
    eff_bom_path = bom_path
    if existing is not None:
        raw_files = existing.get("files", {})
        if isinstance(raw_files, dict):
            for k, v in raw_files.items():
                if isinstance(v, dict):
                    files_map[str(k)] = dict(v)
        if not eff_output_dir:
            eff_output_dir = str(existing.get("output_dir") or "")
        if not eff_bom_path:
            eff_bom_path = str(existing.get("bom_path") or "")

    lower_to_key = {k.lower(): k for k in files_map}
    for task in tasks_in_folder:
        src = task.source_path or task.image_path
        if not src:
            continue
        src_p = Path(src)
        filename = src_p.name
        if not filename:
            continue
        if (not task.file_md5 or task.file_size == 0) and src_p.is_file():
            try:
                md5_h, sz, m_ns = compute_file_md5(src_p)
                task.file_md5 = md5_h
                task.file_size = sz
                task.file_mtime_ns = m_ns
            except OSError:
                pass
        old_key = lower_to_key.get(filename.lower())
        if merge_existing and protect_rich and old_key is not None:
            prev = files_map.get(old_key)
            if isinstance(prev, dict):
                prev_is_rich = (
                    bool(str(prev.get("spec_json") or "").strip())
                    or bool(str(prev.get("part_path") or "").strip())
                    or "完成" in str(prev.get("sw_status") or "")
                    or "完成" in str(prev.get("analyze_status") or "")
                )
                manual_np_flipped = bool(prev.get("manual_non_part")) != bool(task.manual_non_part)
                incoming_is_stub = (
                    not (task.spec_json or "").strip()
                    and not (task.part_path or "").strip()
                    and (task.analyze_status or "") in ("", "待识图")
                    and (task.sw_status or "") in ("", "待建模")
                    and not bool(task.manual_non_part)
                    and not manual_np_flipped
                )
                if prev_is_rich and incoming_is_stub:
                    prev_md5 = str(prev.get("file_md5") or "").strip().lower()
                    cur_md5 = (task.file_md5 or "").strip().lower()
                    if prev_md5 and cur_md5:
                        same_file = prev_md5 == cur_md5
                    else:
                        try:
                            prev_sz = int(prev.get("file_size") or 0)
                            prev_mt = int(prev.get("mtime_ns") or 0)
                        except (TypeError, ValueError):
                            prev_sz = 0
                            prev_mt = 0
                        cur_sz = int(task.file_size or 0)
                        cur_mt = int(task.file_mtime_ns or 0)
                        same_file = (
                            prev_sz > 0
                            and prev_mt > 0
                            and prev_sz == cur_sz
                            and prev_mt == cur_mt
                        )
                    if same_file:
                        logger.info(
                            "已保护目录清单中的既有进度条目，跳过空占位覆盖：%s / %s",
                            folder,
                            filename,
                        )
                        continue
        if old_key is not None and old_key != filename:
            files_map.pop(old_key, None)
        files_map[filename] = _task_to_manifest_entry(task, now)
        lower_to_key[filename.lower()] = filename

    payload = {
        "schema_version": FOLDER_MANIFEST_SCHEMA_VERSION,
        "folder_name": folder.name or str(folder),
        "output_dir": eff_output_dir,
        "bom_path": eff_bom_path,
        "updated_at": now,
        "files": files_map,
    }
    try:
        atomic_write_text(
            folder / FOLDER_MANIFEST_NAME,
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return True, ""
    except (PermissionError, OSError) as exc:
        return False, str(exc)


def _is_internal_cache_path(folder: Path) -> bool:
    for part in folder.parts:
        if part.lower() in INTERNAL_CACHE_DIR_NAMES:
            return True
    return False


def sync_folder_manifests_for_tasks(
    tasks: Sequence[TaskRecord],
    *,
    output_dir: str = "",
    bom_path: str = "",
    protect_rich: bool = True,
) -> List[Tuple[str, str]]:
    """Sync `.bp2sw_folder.json` for every non-cache local source folder referenced by `tasks`."""
    by_folder: Dict[str, Tuple[Path, List[TaskRecord]]] = {}
    for task in tasks:
        src = task.source_path or task.image_path
        if not src:
            continue
        parent = Path(os.path.abspath(src)).parent
        if not parent.is_dir() or _is_internal_cache_path(parent):
            continue
        key = _norm_path_key(str(parent))
        if key not in by_folder:
            by_folder[key] = (parent, [])
        by_folder[key][1].append(task)

    warnings: List[Tuple[str, str]] = []
    for _key, (folder, folder_tasks) in by_folder.items():
        ok, err = save_folder_manifest(
            folder,
            folder_tasks,
            output_dir=output_dir,
            bom_path=bom_path,
            merge_existing=True,
            protect_rich=protect_rich,
        )
        if not ok:
            warnings.append((str(folder), err))
    return warnings


# ======================================================================
# MD5 4-State Smart Reconciliation (Shared by Mode 1 & Mode 2)
# ======================================================================
def _entry_from_task(task: TaskRecord, original_filename: str = "") -> Dict[str, Any]:
    src = task.source_path or task.image_path
    fname = original_filename or (Path(src).name if src else "")
    return {
        "filename": fname,
        "source_path": src,
        "file_md5": (task.file_md5 or "").strip().lower(),
        "file_size": int(task.file_size or 0),
        "mtime_ns": int(task.file_mtime_ns or 0),
        "drawing_number": task.drawing_number,
        "part_name": task.part_name,
        "material": task.material,
        "bom_qty": task.bom_qty,
        "bom_weight_kg": task.bom_weight_kg,
        "rotation_deg": int(task.rotation_deg or 0),
        "spec_json": task.spec_json,
        "custom_script": task.custom_script,
        "calculated_mass_kg": task.calculated_mass_kg,
        "mass_diff_pct": task.mass_diff_pct,
        "notes": task.notes,
        "custom_group": task.custom_group,
        "tags": list(task.tags),
        "manual_non_part": bool(task.manual_non_part),
    }


def _has_spec(entry: Dict[str, Any]) -> bool:
    return bool(str(entry.get("spec_json") or "").strip())


def _has_spec_or_script(entry: Dict[str, Any]) -> bool:
    return bool(str(entry.get("spec_json") or "").strip() or str(entry.get("custom_script") or "").strip())


def _hydrate_task_metadata_from_entry(task: TaskRecord, entry: Dict[str, Any]) -> None:
    if not task.drawing_number and entry.get("drawing_number"):
        task.drawing_number = str(entry["drawing_number"])
    if not task.part_name and entry.get("part_name"):
        task.part_name = str(entry["part_name"])
    if not task.material and entry.get("material"):
        task.material = str(entry["material"])
    if not task.bom_qty and entry.get("bom_qty"):
        task.bom_qty = str(entry["bom_qty"])
    if task.bom_weight_kg is None and entry.get("bom_weight_kg") is not None:
        task.bom_weight_kg = entry["bom_weight_kg"]
    if entry.get("calculated_mass_kg") is not None:
        task.calculated_mass_kg = entry["calculated_mass_kg"]
    if entry.get("mass_diff_pct") is not None:
        task.mass_diff_pct = entry["mass_diff_pct"]
    if not task.custom_group and entry.get("custom_group"):
        task.custom_group = str(entry["custom_group"]).strip()
    if not task.tags and entry.get("tags"):
        task.tags = normalize_task_tags(entry["tags"])
    if not task.manual_non_part and bool(entry.get("manual_non_part")):
        task.manual_non_part = True


def accept_modified_task_spec(task: TaskRecord) -> bool:
    """Confirm reusing preserved spec/script for a modified drawing's new MD5."""
    if task.md5_state != "modified" and not (task.previous_spec_json or "").strip():
        return False
    if not (task.spec_json or "").strip() and (task.previous_spec_json or "").strip():
        task.spec_json = task.previous_spec_json
    if not (task.custom_script or "").strip() and (task.previous_custom_script or "").strip():
        task.custom_script = task.previous_custom_script
    task.md5_state = "exact"
    task.previous_md5 = ""
    task.previous_spec_json = ""
    task.previous_custom_script = ""
    task.analyze_status = "已缓存(MD5)"
    task.notes = "已人工确认沿用旧规格并更新文件 MD5"
    return True


def reconcile_imported_tasks(
    incoming_tasks: Sequence[TaskRecord],
    *,
    folder_manifests_by_dir: Optional[Dict[str, Dict[str, Any]]] = None,
    active_package: Optional[EquipmentProjectPackage] = None,
    scanned_dirs: Optional[Sequence[str]] = None,
    existing_tasks: Optional[Sequence[TaskRecord]] = None,
) -> ReconciliationReport:
    """Run MD5 4-state reconciliation (exact, modified, missing/moved, new) across Mode 1 & Mode 2."""
    report = ReconciliationReport()

    # 1. Ensure MD5 / size / mtime_ns are populated for all incoming local files
    for task in incoming_tasks:
        src = task.source_path or task.image_path
        if src and os.path.isfile(src) and (not task.file_md5 or task.file_size == 0):
            try:
                md5_h, sz, m_ns = compute_file_md5(src)
                task.file_md5 = md5_h
                task.file_size = sz
                task.file_mtime_ns = m_ns
            except OSError:
                pass

    # 2. Load/normalize per-folder manifests
    norm_manifests: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    if folder_manifests_by_dir is not None:
        for raw_dir, manifest in folder_manifests_by_dir.items():
            if not raw_dir or not isinstance(manifest, dict):
                continue
            abs_dir = os.path.abspath(raw_dir)
            norm_manifests[_norm_path_key(abs_dir)] = (abs_dir, manifest)
    else:
        probe_dirs: List[str] = []
        for d in scanned_dirs or ():
            if d:
                probe_dirs.append(os.path.abspath(d))
        for task in incoming_tasks:
            src = task.source_path or task.image_path
            if src:
                probe_dirs.append(os.path.abspath(str(Path(src).parent)))
        seen_probe: Set[str] = set()
        for d in probe_dirs:
            dk = _norm_path_key(d)
            if dk in seen_probe:
                continue
            seen_probe.add(dk)
            manifest = load_folder_manifest(d)
            if manifest is not None:
                norm_manifests[dk] = (d, manifest)

    # 3. Build lookup indices from manifests
    md5_by_dir: Dict[str, Dict[str, Dict[str, Any]]] = {}
    md5_all: Dict[str, Tuple[Dict[str, Any], str]] = {}
    fname_by_dir: Dict[str, Dict[str, Dict[str, Any]]] = {}
    dno_all: Dict[str, Dict[str, Any]] = {}

    for dk, (_abs_dir, manifest) in norm_manifests.items():
        files_dict = manifest.get("files", {})
        if not isinstance(files_dict, dict):
            continue
        dir_md5_map = md5_by_dir.setdefault(dk, {})
        dir_fn_map = fname_by_dir.setdefault(dk, {})
        for fname, entry in files_dict.items():
            if not isinstance(entry, dict):
                continue
            e_md5 = str(entry.get("file_md5") or "").strip().lower()
            dir_fn_map[str(fname).lower()] = entry
            if e_md5 and (_has_spec(entry) or e_md5 not in dir_md5_map):
                dir_md5_map[e_md5] = entry
            if e_md5 and _has_spec(entry) and e_md5 not in md5_all:
                md5_all[e_md5] = (entry, "other_folder_manifest")
            e_dno = normalize_drawing_no(str(entry.get("drawing_number") or guess_drawing_no_from_filename(fname)))
            if e_dno and _has_spec_or_script(entry) and e_dno not in dno_all:
                dno_all[e_dno] = entry

    # 4. Build lookup indices from active_package (Mode 1)
    pkg_md5: Dict[str, Dict[str, Any]] = {}
    pkg_fname_by_dir: Dict[str, Dict[str, Dict[str, Any]]] = {}
    pkg_fname_any: Dict[str, Dict[str, Any]] = {}
    pkg_dno: Dict[str, Dict[str, Any]] = {}
    pkg_snapshots: Dict[str, Dict[str, Any]] = {}
    pkg_existing_paths_by_md5: Dict[str, List[str]] = {}

    if active_package is not None:
        for item in active_package.list_drawing_entries():
            t_pkg: TaskRecord = item["task"]
            orig_fn = item["original_filename"]
            entry = _entry_from_task(t_pkg, original_filename=orig_fn)
            e_md5 = entry["file_md5"]
            if e_md5 and (_has_spec(entry) or e_md5 not in pkg_md5):
                pkg_md5[e_md5] = entry
            src_p = entry["source_path"]
            if e_md5 and src_p and os.path.isfile(src_p):
                pkg_existing_paths_by_md5.setdefault(e_md5, []).append(os.path.abspath(src_p))
            fn_low = (entry["filename"] or "").lower()
            if fn_low:
                if src_p:
                    p_dk = _norm_path_key(str(Path(src_p).parent))
                    pkg_fname_by_dir.setdefault(p_dk, {})[fn_low] = entry
                if _has_spec_or_script(entry) or fn_low not in pkg_fname_any:
                    pkg_fname_any[fn_low] = entry
            e_dno = normalize_drawing_no(t_pkg.drawing_number or guess_drawing_no_from_filename(entry["filename"]))
            if e_dno and _has_spec_or_script(entry) and e_dno not in pkg_dno:
                pkg_dno[e_dno] = entry

        pkg_snapshots = active_package.load_folder_snapshots()

    # 5. Classify each incoming task (Exact / Modified / New)
    incoming_names_by_dir: Dict[str, Set[str]] = {}
    incoming_paths_by_md5: Dict[str, List[str]] = {}

    for task in incoming_tasks:
        src = task.source_path or task.image_path
        abs_src = os.path.abspath(src) if src else ""
        fname = Path(abs_src).name if abs_src else ""
        dk = _norm_path_key(str(Path(abs_src).parent)) if abs_src else ""
        md5 = (task.file_md5 or "").strip().lower()
        norm_dno = normalize_drawing_no(task.drawing_number or guess_drawing_no_from_filename(fname))

        if dk and fname:
            incoming_names_by_dir.setdefault(dk, set()).add(fname.lower())
        if md5 and abs_src:
            incoming_paths_by_md5.setdefault(md5, []).append(abs_src)

        # State 1: Exact MD5 Hit (with valid non-empty spec_json)
        exact_entry: Optional[Dict[str, Any]] = None
        exact_origin = ""
        if md5:
            cand = md5_by_dir.get(dk, {}).get(md5)
            if cand is not None and _has_spec(cand):
                exact_entry = cand
                exact_origin = "folder_manifest"
            elif md5 in md5_all and _has_spec(md5_all[md5][0]):
                exact_entry, exact_origin = md5_all[md5]
            elif md5 in pkg_md5 and _has_spec(pkg_md5[md5]):
                exact_entry = pkg_md5[md5]
                exact_origin = "project_package"

        if exact_entry is not None:
            task.spec_json = str(exact_entry.get("spec_json") or "")
            if exact_entry.get("custom_script"):
                task.custom_script = str(exact_entry["custom_script"])
            task.rotation_deg = int(exact_entry.get("rotation_deg") or 0)
            _hydrate_task_metadata_from_entry(task, exact_entry)
            task.previous_md5 = ""
            task.previous_spec_json = ""
            task.previous_custom_script = ""
            task.md5_state = "exact"
            task.analyze_status = "已缓存(MD5)"
            prev_notes = str(exact_entry.get("notes") or "").strip()
            task.notes = prev_notes or "命中 MD5 缓存，免重新 AI 识图"
            report.exact_hits.append(
                ReconcileExactHit(
                    task_id=task.task_id,
                    drawing_number=task.drawing_number,
                    filename=fname,
                    file_md5=md5,
                    source_origin=exact_origin,
                )
            )
            continue

        # State 2: Modified File (same filename in folder/package OR same normalized drawing_number, different MD5)
        mod_entry: Optional[Dict[str, Any]] = None
        mod_reason = ""
        if fname:
            cand_same_dir = fname_by_dir.get(dk, {}).get(fname.lower())
            if cand_same_dir is not None and _has_spec_or_script(cand_same_dir):
                old_m = str(cand_same_dir.get("file_md5") or "").strip().lower()
                if old_m != md5:
                    mod_entry = cand_same_dir
                    mod_reason = "同目录同名文件"
            if mod_entry is None:
                cand_pkg = pkg_fname_by_dir.get(dk, {}).get(fname.lower()) or pkg_fname_any.get(fname.lower())
                if cand_pkg is not None and _has_spec_or_script(cand_pkg):
                    old_m = str(cand_pkg.get("file_md5") or "").strip().lower()
                    if old_m != md5:
                        mod_entry = cand_pkg
                        mod_reason = "项目包同名文件"
        if mod_entry is None and norm_dno:
            cand_dno = dno_all.get(norm_dno) or pkg_dno.get(norm_dno)
            if cand_dno is not None and _has_spec_or_script(cand_dno):
                old_m = str(cand_dno.get("file_md5") or "").strip().lower()
                if old_m != md5:
                    mod_entry = cand_dno
                    mod_reason = "同图号匹配"

        if mod_entry is not None:
            old_md5 = str(mod_entry.get("file_md5") or "").strip().lower()
            old_spec = str(mod_entry.get("spec_json") or "")
            old_script = str(mod_entry.get("custom_script") or "")
            task.previous_md5 = old_md5
            task.previous_spec_json = old_spec
            task.previous_custom_script = old_script
            task.spec_json = old_spec
            task.custom_script = old_script
            if not task.rotation_deg and mod_entry.get("rotation_deg"):
                task.rotation_deg = int(mod_entry["rotation_deg"])
            _hydrate_task_metadata_from_entry(task, mod_entry)
            task.md5_state = "modified"
            task.analyze_status = "待复核(MD5变化)"
            task.notes = (
                "图纸文件MD5已变化（可能为改版或仅重存），已保留旧规格与脚本；"
                "右键可选择【沿用旧规格并更新MD5】或【重新AI识图】"
            )
            report.modified_files.append(
                ReconcileModifiedItem(
                    task_id=task.task_id,
                    drawing_number=task.drawing_number,
                    filename=fname,
                    old_md5=old_md5,
                    new_md5=md5,
                    match_reason=mod_reason,
                )
            )
            continue

        # State 4: New Drawing (still preserve user annotations if MD5/filename existed in prior manifest without spec)
        prior_meta_entry: Optional[Dict[str, Any]] = None
        if md5:
            prior_meta_entry = md5_by_dir.get(dk, {}).get(md5) or pkg_md5.get(md5)
        if prior_meta_entry is None and fname:
            prior_meta_entry = fname_by_dir.get(dk, {}).get(fname.lower()) or pkg_fname_by_dir.get(dk, {}).get(fname.lower())
        if prior_meta_entry is not None:
            if not task.custom_group and prior_meta_entry.get("custom_group"):
                task.custom_group = str(prior_meta_entry["custom_group"]).strip()
            if not task.tags and prior_meta_entry.get("tags"):
                task.tags = normalize_task_tags(prior_meta_entry["tags"])
            if not task.manual_non_part and bool(prior_meta_entry.get("manual_non_part")):
                task.manual_non_part = True
        task.md5_state = "new"
        if not task.analyze_status:
            task.analyze_status = "待识图"
        report.new_files.append(
            ReconcileNewItem(
                task_id=task.task_id,
                drawing_number=task.drawing_number,
                filename=fname,
                file_md5=md5,
            )
        )

    # 6. State 3: Missing & Moved Drawings
    scanned_dir_keys: Set[str] = {_norm_path_key(d) for d in (scanned_dirs or ()) if d}
    relevant_dirs: Dict[str, Tuple[str, Dict[str, Dict[str, Any]]]] = {}

    for dk, (abs_dir, manifest) in norm_manifests.items():
        files_dict = manifest.get("files", {})
        if isinstance(files_dict, dict):
            relevant_dirs[dk] = (abs_dir, dict(files_dict))

    incoming_dir_keys = set(incoming_names_by_dir.keys())
    for dk, snap in pkg_snapshots.items():
        if dk not in scanned_dir_keys and dk not in incoming_dir_keys and dk not in relevant_dirs:
            continue
        snap_files = snap.get("files", {})
        if not isinstance(snap_files, dict):
            continue
        if dk not in relevant_dirs:
            relevant_dirs[dk] = (str(snap["folder_path"]), dict(snap_files))
        else:
            existing_map = relevant_dirs[dk][1]
            existing_low = {k.lower() for k in existing_map}
            for fn, ent in snap_files.items():
                if fn.lower() not in existing_low:
                    existing_map[fn] = ent

    existing_paths_by_md5: Dict[str, List[str]] = {}
    for ex_t in existing_tasks or ():
        ex_src = ex_t.source_path or ex_t.image_path
        ex_md5 = (ex_t.file_md5 or "").strip().lower()
        if ex_md5 and ex_src and os.path.isfile(ex_src):
            existing_paths_by_md5.setdefault(ex_md5, []).append(os.path.abspath(ex_src))

    reported_missing_keys: Set[Tuple[str, str]] = set()
    for dk, (folder_display, prev_files) in relevant_dirs.items():
        cur_names = incoming_names_by_dir.get(dk, set())
        for prev_fn, prev_entry in prev_files.items():
            if not isinstance(prev_entry, dict):
                continue
            fn_low = str(prev_fn).lower()
            if fn_low in cur_names:
                continue
            dedup_key = (dk, fn_low)
            if dedup_key in reported_missing_keys:
                continue
            candidate_path = Path(folder_display) / prev_fn
            if candidate_path.is_file():
                continue
            reported_missing_keys.add(dedup_key)

            prev_md5 = str(prev_entry.get("file_md5") or "").strip().lower()
            prev_dno = str(prev_entry.get("drawing_number") or guess_drawing_no_from_filename(prev_fn))
            prev_part = str(prev_entry.get("part_name") or "")
            cand_norm = _norm_path_key(str(candidate_path))

            moved_to: Optional[str] = None
            if prev_md5:
                for p_inc in incoming_paths_by_md5.get(prev_md5, ()):
                    if _norm_path_key(p_inc) != cand_norm:
                        moved_to = p_inc
                        break
                if moved_to is None:
                    for p_ex in existing_paths_by_md5.get(prev_md5, ()):
                        if _norm_path_key(p_ex) != cand_norm:
                            moved_to = p_ex
                            break
                if moved_to is None:
                    for p_pkg in pkg_existing_paths_by_md5.get(prev_md5, ()):
                        if _norm_path_key(p_pkg) != cand_norm:
                            moved_to = p_pkg
                            break

            if moved_to is not None:
                report.moved_files.append(
                    ReconcileMovedItem(
                        old_folder=folder_display,
                        old_filename=str(prev_fn),
                        new_path=moved_to,
                        drawing_number=prev_dno,
                        file_md5=prev_md5,
                    )
                )
            else:
                report.missing_files.append(
                    ReconcileMissingItem(
                        folder=folder_display,
                        filename=str(prev_fn),
                        drawing_number=prev_dno,
                        part_name=prev_part,
                        file_md5=prev_md5,
                    )
                )

    return report
