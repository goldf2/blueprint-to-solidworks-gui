"""Companion sidecar folder storage layout (<stem>/<stem>.bp2sw.json + .preview/)."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import atomic_write_text
from .schemas import TaskRecord, normalize_task_tags

SIDECAR_SCHEMA_VERSION: int = 1
SIDECAR_SUFFIX: str = ".bp2sw.json"
PREVIEW_DIR_NAME: str = ".preview"

_INVALID_STEM_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_SHA256_CHUNK_BYTES: int = 65536
_FILE_ATTRIBUTE_HIDDEN: int = 0x02


@dataclass(frozen=True)
class CompanionLayout:
    source_path: Path
    companion_dir: Path
    meta_json_path: Path
    sldprt_path: Path
    step_path: Path
    slddrw_path: Path
    pdf_path: Path
    dwg_path: Path
    preview_dir: Path
    preview_3d_png: Path
    preview_3d_back_png: Path
    preview_drw_png: Path
    preview_stl_path: Path
    preview_upright_png: Path
    preview_dxf_path: Path = Path()


@dataclass(frozen=True)
class ScannedSidecarEntry:
    source_path: Path
    layout: CompanionLayout
    sidecar_path: Optional[Path]
    data: Optional[Dict[str, Any]]
    freshness: str  # "none" | "fresh" | "stale_source_modified" | "missing_source"


_PRESERVED_EXTRA_KEYS: Tuple[str, ...] = (
    "source_kind",
    "vector_summary",
    "title_block_attrs",
    "theoretical_mass_kg",
    "failed_boss_count",
    "failed_cut_count",
    "failed_feature_details",
    "unconsumed_sketch_count",
    "drawing_only",
    "output_layout",
    "centralized_artifacts",
)


def sanitize_companion_stem(stem: str) -> str:
    """Return a cross-platform (Windows/macOS) safe folder and file stem."""
    cleaned_chars = [
        ch
        for ch in str(stem or "")
        if ord(ch) >= 32 and ch not in _INVALID_STEM_CHARS
    ]
    cleaned = "".join(cleaned_chars).strip().rstrip(". ")
    if not cleaned:
        return "Part"
    base_before_dot = cleaned.split(".", 1)[0].strip().upper()
    if base_before_dot in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_part"
    return cleaned


def is_companion_output_dir(dir_path: str | Path) -> bool:
    """Fast check returning True if dir_path directly contains any *.bp2sw.json file."""
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                if entry.name.lower().endswith(SIDECAR_SUFFIX) and entry.is_file(follow_symlinks=False):
                    return True
    except OSError:
        return False
    return False


def _is_conflicting_user_dir(dir_path: Path) -> bool:
    """True when dir_path exists, is not a companion output dir, and has non-.preview entries."""
    if not dir_path.is_dir():
        return False
    if is_companion_output_dir(dir_path):
        return False
    preview_low = PREVIEW_DIR_NAME.lower()
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                if entry.name.lower() != preview_low:
                    return True
    except OSError:
        return False
    return False


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _meta_belongs_to_other_source(dir_path: Path, stem: str, source_filename: str) -> bool:
    meta_path = dir_path / f"{stem}{SIDECAR_SUFFIX}"
    if not meta_path.is_file():
        return False
    data = _read_json_dict(meta_path)
    if data is None:
        return False
    recorded = str(data.get("source_filename") or "").strip()
    return bool(recorded) and recorded.lower() != source_filename.lower()


def _build_layout(src: Path, companion_dir: Path, artifact_stem: str) -> CompanionLayout:
    preview_dir = companion_dir / PREVIEW_DIR_NAME
    return CompanionLayout(
        source_path=src,
        companion_dir=companion_dir,
        meta_json_path=companion_dir / f"{artifact_stem}{SIDECAR_SUFFIX}",
        sldprt_path=companion_dir / f"{artifact_stem}.SLDPRT",
        step_path=companion_dir / f"{artifact_stem}.STEP",
        slddrw_path=companion_dir / f"{artifact_stem}.SLDDRW",
        pdf_path=companion_dir / f"{artifact_stem}.pdf",
        dwg_path=companion_dir / f"{artifact_stem}.dwg",
        preview_dir=preview_dir,
        preview_3d_png=preview_dir / f"{artifact_stem}_3d.png",
        preview_3d_back_png=preview_dir / f"{artifact_stem}_3d_back.png",
        preview_drw_png=preview_dir / f"{artifact_stem}_drw.png",
        preview_stl_path=preview_dir / f"{artifact_stem}.stl",
        preview_upright_png=preview_dir / f"{artifact_stem}_upright.png",
        preview_dxf_path=preview_dir / f"{artifact_stem}.dxf",
    )


def resolve_companion_layout(source_path: str | Path) -> CompanionLayout:
    """Resolve deterministic, collision-safe companion folder layout next to source_path."""
    src = Path(source_path)
    parent = src.parent
    src_name = src.name
    safe_stem = sanitize_companion_stem(src.stem)
    ext_raw = src.suffix.lstrip(".")
    ext_no_dot = sanitize_companion_stem(ext_raw).lower() if ext_raw else "file"

    chosen_stem = safe_stem
    cand_dir = parent / chosen_stem

    # Conflict guard 1: avoid polluting existing non-empty user directories.
    if _is_conflicting_user_dir(cand_dir):
        suffix_idx = 0
        while True:
            cand_stem = f"{safe_stem}_bp2sw" if suffix_idx == 0 else f"{safe_stem}_bp2sw_{suffix_idx + 1}"
            alt_dir = parent / cand_stem
            if not _is_conflicting_user_dir(alt_dir) and not _meta_belongs_to_other_source(
                alt_dir, cand_stem, src_name
            ):
                chosen_stem = cand_stem
                cand_dir = alt_dir
                break
            suffix_idx += 1
    # Conflict guard 2: same stem with different extension (e.g. P-001.dwg vs P-001.jpg).
    elif _meta_belongs_to_other_source(cand_dir, chosen_stem, src_name):
        suffix_idx = 0
        while True:
            cand_stem = (
                f"{safe_stem}_{ext_no_dot}"
                if suffix_idx == 0
                else f"{safe_stem}_{ext_no_dot}_{suffix_idx + 1}"
            )
            alt_dir = parent / cand_stem
            if not _is_conflicting_user_dir(alt_dir) and not _meta_belongs_to_other_source(
                alt_dir, cand_stem, src_name
            ):
                chosen_stem = cand_stem
                cand_dir = alt_dir
                break
            suffix_idx += 1

    return _build_layout(src, cand_dir, chosen_stem)


def _validate_dir_containment(parent_resolved: Path, target: Path, label: str) -> Tuple[bool, str]:
    try:
        is_link = target.is_symlink()
        target_resolved = target.resolve()
    except (OSError, ValueError) as exc:
        return False, f"无法校验{label}路径：{exc}"
    if is_link and not target_resolved.is_relative_to(parent_resolved):
        return False, f"{label}为越界符号链接，已拒绝写入：{target}"
    if not target_resolved.is_relative_to(parent_resolved):
        return False, f"{label}超出源图纸目录范围，已拒绝写入：{target}"
    return True, ""


def ensure_companion_dirs(layout: CompanionLayout) -> Tuple[bool, str]:
    """Create companion_dir and hidden .preview dir with symlink containment guard."""
    try:
        parent_resolved = layout.source_path.parent.resolve()
    except (OSError, ValueError) as exc:
        return False, str(exc)

    ok_c, err_c = _validate_dir_containment(parent_resolved, layout.companion_dir, "伴生目录")
    if not ok_c:
        return False, err_c
    ok_p, err_p = _validate_dir_containment(parent_resolved, layout.preview_dir, "预览目录")
    if not ok_p:
        return False, err_p

    try:
        layout.companion_dir.mkdir(parents=True, exist_ok=True)
        layout.preview_dir.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as exc:
        return False, str(exc)

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            attrs = kernel32.GetFileAttributesW(str(layout.preview_dir))
            if attrs != 0xFFFFFFFF and not (attrs & _FILE_ATTRIBUTE_HIDDEN):
                kernel32.SetFileAttributesW(str(layout.preview_dir), attrs | _FILE_ATTRIBUTE_HIDDEN)
            elif attrs == 0xFFFFFFFF:
                kernel32.SetFileAttributesW(str(layout.preview_dir), _FILE_ATTRIBUTE_HIDDEN)
        except Exception:
            pass
    return True, ""


def compute_file_sha256(path: str | Path) -> str:
    """Compute SHA-256 hex digest using 64KB chunked reads."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_SHA256_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _rel_artifact_path(companion_dir: Path, target_path: str | Path) -> str:
    raw = str(target_path or "").strip()
    if not raw:
        return ""
    try:
        base_resolved = companion_dir.resolve()
        target_resolved = Path(raw).resolve()
        if target_resolved.is_relative_to(base_resolved):
            return target_resolved.relative_to(base_resolved).as_posix()
    except (OSError, ValueError):
        return ""
    return ""


def _resolve_safe_artifact_path(companion_dir: Path, rel_val: object) -> str:
    if not isinstance(rel_val, str):
        return ""
    cleaned = rel_val.strip()
    if not cleaned or "\x00" in cleaned:
        return ""
    # Reject absolute paths or Windows drive-prefixed paths.
    if os.path.isabs(cleaned) or cleaned.startswith(("/", "\\")):
        return ""
    if len(cleaned) >= 2 and cleaned[1] == ":":
        return ""
    posix_cleaned = cleaned.replace("\\", "/")
    parts = [p for p in PurePosixPath(posix_cleaned).parts if p not in ("", ".")]
    if not parts or ".." in parts:
        return ""
    try:
        base_resolved = companion_dir.resolve()
        cur = base_resolved
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return ""
        cand_resolved = cur.resolve()
        if not cand_resolved.is_relative_to(base_resolved):
            return ""
        return str(cand_resolved)
    except (OSError, ValueError):
        return ""


def _parse_json_object(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_list(raw: str) -> List[Any]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def save_sidecar_json(
    task: TaskRecord,
    layout: Optional[CompanionLayout] = None,
    *,
    force_rehash: bool = False,
) -> Tuple[bool, str]:
    """Atomically write <stem>.bp2sw.json next to source blueprint in its companion folder."""
    src_str = (task.source_path or task.image_path or "").strip()
    if layout is None:
        if not src_str:
            return False, "缺少源图纸路径"
        layout = resolve_companion_layout(src_str)
    if not src_str:
        src_str = str(layout.source_path)

    if not layout.source_path.parent.is_dir():
        return False, f"源图纸目录不存在：{layout.source_path.parent}"

    ok, err = ensure_companion_dirs(layout)
    if not ok:
        return False, err

    existing: Optional[Dict[str, Any]] = None
    if layout.meta_json_path.is_file() and not layout.meta_json_path.is_symlink():
        existing = _read_json_dict(layout.meta_json_path)

    source_sha256 = ""
    src_path = Path(src_str)
    file_size = int(task.file_size or 0)
    mtime_ns = int(task.file_mtime_ns or 0)
    if src_path.is_file():
        try:
            st = src_path.stat()
            file_size = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
            cached_sha = ""
            if not force_rehash and existing is not None:
                ex_sha = str(existing.get("source_sha256") or "").strip()
                ex_size = existing.get("file_size")
                ex_mtime = existing.get("mtime_ns")
                if (
                    ex_sha
                    and isinstance(ex_size, int)
                    and not isinstance(ex_size, bool)
                    and isinstance(ex_mtime, int)
                    and not isinstance(ex_mtime, bool)
                    and ex_size == file_size
                    and ex_mtime == mtime_ns
                    and (
                        task.file_size <= 0
                        or (task.file_size == file_size and task.file_mtime_ns == mtime_ns)
                    )
                ):
                    cached_sha = ex_sha
            source_sha256 = cached_sha if cached_sha else compute_file_sha256(src_path)
        except OSError:
            source_sha256 = ""

    stl_src = str(getattr(task, "preview_stl_path", "") or "")
    if not stl_src and layout.preview_stl_path.is_file():
        stl_src = str(layout.preview_stl_path)
    upright_src = str(getattr(task, "preview_upright_path", "") or "")
    if not upright_src and layout.preview_upright_png.is_file():
        upright_src = str(layout.preview_upright_png)

    artifacts = {
        "sldprt": _rel_artifact_path(layout.companion_dir, task.part_path),
        "step": _rel_artifact_path(layout.companion_dir, task.step_path),
        "slddrw": _rel_artifact_path(layout.companion_dir, task.drawing_path),
        "pdf": _rel_artifact_path(layout.companion_dir, task.pdf_path),
        "dwg": _rel_artifact_path(layout.companion_dir, task.dwg_path),
        "preview_3d": _rel_artifact_path(layout.companion_dir, task.preview_3d_path),
        "preview_3d_back": _rel_artifact_path(layout.companion_dir, task.preview_3d_back_path),
        "preview_drw": _rel_artifact_path(layout.companion_dir, task.preview_drw_path),
        "preview_stl": _rel_artifact_path(layout.companion_dir, stl_src),
        "preview_upright": _rel_artifact_path(layout.companion_dir, upright_src),
    }
    if existing is not None:
        existing_artifacts = existing.get("artifacts")
        if isinstance(existing_artifacts, dict):
            existing_dxf = existing_artifacts.get("dxf")
            if isinstance(existing_dxf, str) and existing_dxf.strip():
                resolved_dxf = _resolve_safe_artifact_path(layout.companion_dir, existing_dxf)
                if resolved_dxf:
                    artifacts["dxf"] = _rel_artifact_path(layout.companion_dir, resolved_dxf)

    payload: Dict[str, Any] = {
        "schema_version": SIDECAR_SCHEMA_VERSION,
        "source_filename": src_path.name,
        "source_sha256": source_sha256,
        "file_md5": task.file_md5,
        "file_size": file_size,
        "mtime_ns": mtime_ns,
        "rotation_deg": int(task.rotation_deg or 0),
        "drawing_number": task.drawing_number,
        "part_name": task.part_name,
        "material": task.material,
        "bom_qty": task.bom_qty,
        "bom_weight_kg": task.bom_weight_kg,
        "analyze_status": task.analyze_status,
        "sw_status": task.sw_status,
        "qa_status": task.qa_status,
        "spec": _parse_json_object(task.spec_json),
        "custom_script": task.custom_script,
        "calculated_mass_kg": task.calculated_mass_kg,
        "mass_diff_pct": task.mass_diff_pct,
        "qa": {
            "status": task.qa_status,
            "score": task.qa_score,
            "score_3d": task.qa_3d_score,
            "score_2d": task.qa_2d_score,
            "orig_dim_count": task.qa_orig_dim_count,
            "gen_dim_count": task.qa_gen_dim_count,
            "repair_round": int(task.qa_repair_round or 0),
            "reannotate_round": int(task.qa_reannotate_round or 0),
            "summary": task.qa_summary,
            "issues": _parse_json_list(task.qa_issues_json),
            "last_issues": task.qa_last_issues,
        },
        "artifacts": artifacts,
        "ai_usage": {
            "input_tokens": int(task.ai_input_tokens or 0),
            "output_tokens": int(task.ai_output_tokens or 0),
            "thinking_tokens": int(task.ai_thinking_tokens or 0),
            "cache_read_tokens": int(task.ai_cache_read_tokens or 0),
            "total_tokens": int(task.ai_total_tokens or 0),
            "call_count": int(task.ai_call_count or 0),
            "elapsed_sec": float(task.ai_elapsed_sec or 0.0),
            "model_used": task.ai_model_used,
        },
        "notes": task.notes,
        "custom_group": task.custom_group,
        "tags": list(task.tags),
        "manual_non_part": bool(task.manual_non_part),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    if existing is not None:
        for extra_key in _PRESERVED_EXTRA_KEYS:
            extra_val = existing.get(extra_key)
            if extra_val:
                payload[extra_key] = extra_val

    try:
        atomic_write_text(
            layout.meta_json_path,
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except (PermissionError, OSError) as exc:
        return False, str(exc)
    return True, ""


def save_sidecar_dict_atomic(layout: CompanionLayout, payload: Dict[str, Any]) -> Tuple[bool, str]:
    """Atomically write an arbitrary schema_version=1 sidecar dict without TaskRecord/Qt."""
    if not layout.source_path.parent.is_dir():
        return False, f"源图纸目录不存在：{layout.source_path.parent}"
    ok, err = ensure_companion_dirs(layout)
    if not ok:
        return False, err

    out_payload: Dict[str, Any] = dict(payload)
    out_payload["schema_version"] = SIDECAR_SCHEMA_VERSION
    out_payload["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

    try:
        atomic_write_text(
            layout.meta_json_path,
            json.dumps(out_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except (PermissionError, OSError) as exc:
        return False, str(exc)
    return True, ""


def load_sidecar_json(source_path: str | Path) -> Optional[Dict[str, Any]]:
    """Read and minimally validate <stem>.bp2sw.json next to source_path."""
    if not str(source_path or "").strip():
        return None
    layout = resolve_companion_layout(source_path)
    meta = layout.meta_json_path
    try:
        if meta.is_symlink() or layout.companion_dir.is_symlink():
            return None
        parent_resolved = layout.source_path.parent.resolve()
        companion_resolved = layout.companion_dir.resolve()
        if not companion_resolved.is_relative_to(parent_resolved):
            return None
        if not meta.is_file():
            return None
        meta_resolved = meta.resolve()
        if not meta_resolved.is_relative_to(companion_resolved):
            return None
    except (OSError, ValueError):
        return None
    data = _read_json_dict(meta)
    if data is None:
        return None
    schema_ver = data.get("schema_version")
    if isinstance(schema_ver, bool) or schema_ver != SIDECAR_SCHEMA_VERSION:
        return None
    return data


def verify_sidecar_freshness(
    source_path: str | Path,
    data: Optional[Dict[str, Any]],
) -> str:
    """Compare recorded source_sha256 in sidecar dict against current source file."""
    if data is None:
        return "none"
    src = Path(source_path)
    if not src.is_file():
        return "missing_source"
    recorded = str(data.get("source_sha256") or "").strip().lower()
    if not recorded:
        return "stale_source_modified"
    try:
        actual = compute_file_sha256(src).lower()
    except OSError:
        return "missing_source" if not src.exists() else "stale_source_modified"
    return "fresh" if actual == recorded else "stale_source_modified"


def scan_blueprints_with_sidecars(
    root_dir: str | Path,
    *,
    recursive: bool = True,
) -> List[ScannedSidecarEntry]:
    """Scan blueprint files under root_dir, attaching validated sidecars and freshness state."""
    from .cad_ingest import ALL_SUPPORTED_EXTS
    from .folder_scanner import is_ignored_dir_name

    root = Path(root_dir)
    if not root.is_dir():
        return []
    try:
        root_resolved = root.resolve()
    except (OSError, ValueError):
        return []

    candidate_files: List[Path] = []
    if not recursive:
        try:
            for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if item.is_symlink() or not item.is_file():
                    continue
                if item.suffix.lower() in ALL_SUPPORTED_EXTS:
                    candidate_files.append(item)
        except OSError:
            return []
    else:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            kept_dirs: List[str] = []
            for dname in sorted(dirnames):
                if is_ignored_dir_name(dname):
                    continue
                cand_dir = base / dname
                if cand_dir.is_symlink():
                    continue
                if is_companion_output_dir(cand_dir):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                fpath = base / fname
                if fpath.is_symlink():
                    continue
                if fpath.suffix.lower() in ALL_SUPPORTED_EXTS:
                    candidate_files.append(fpath)

    entries: List[ScannedSidecarEntry] = []
    for src in sorted(candidate_files, key=lambda p: str(p).lower()):
        try:
            src_resolved = src.resolve()
        except (OSError, ValueError):
            continue
        if not src_resolved.is_relative_to(root_resolved):
            continue
        layout = resolve_companion_layout(src)
        data: Optional[Dict[str, Any]] = None
        meta = layout.meta_json_path
        try:
            if not meta.is_symlink() and meta.is_file():
                comp_resolved = layout.companion_dir.resolve()
                meta_resolved = meta.resolve()
                if (
                    not layout.companion_dir.is_symlink()
                    and comp_resolved.is_relative_to(root_resolved)
                    and meta_resolved.is_relative_to(comp_resolved)
                ):
                    data = load_sidecar_json(src)
        except (OSError, ValueError):
            data = None
        freshness = verify_sidecar_freshness(src, data)
        entries.append(
            ScannedSidecarEntry(
                source_path=src,
                layout=layout,
                sidecar_path=meta if data is not None else None,
                data=data,
                freshness=freshness,
            )
        )
    return entries


def _opt_float(val: object) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _opt_int(val: object) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    return None


def hydrate_task_from_sidecar(task: TaskRecord) -> bool:
    """Hydrate a TaskRecord from its companion <stem>.bp2sw.json if present and valid."""
    src_str = (task.source_path or task.image_path or "").strip()
    if not src_str:
        return False
    data = load_sidecar_json(src_str)
    if data is None:
        return False

    layout = resolve_companion_layout(src_str)

    recorded_sha = str(data.get("source_sha256") or "").strip().lower()
    src_path = Path(src_str)
    if recorded_sha and src_path.is_file():
        try:
            cur_sha = compute_file_sha256(src_path).lower()
            task.md5_state = "unchanged" if cur_sha == recorded_sha else "modified"
        except OSError:
            pass

    if isinstance(data.get("file_md5"), str) and data["file_md5"]:
        task.file_md5 = data["file_md5"]
    if isinstance(data.get("file_size"), int) and not isinstance(data["file_size"], bool):
        task.file_size = max(0, data["file_size"])
    if isinstance(data.get("mtime_ns"), int) and not isinstance(data["mtime_ns"], bool):
        task.file_mtime_ns = max(0, data["mtime_ns"])
    if isinstance(data.get("rotation_deg"), int) and not isinstance(data["rotation_deg"], bool):
        task.rotation_deg = int(data["rotation_deg"]) % 360

    for key in ("drawing_number", "part_name", "material", "bom_qty", "custom_script", "notes", "custom_group"):
        val = data.get(key)
        if isinstance(val, str) and (val or key in ("custom_script", "notes", "custom_group")):
            setattr(task, key, val)

    if "bom_weight_kg" in data:
        task.bom_weight_kg = _opt_float(data.get("bom_weight_kg"))
    if "calculated_mass_kg" in data:
        task.calculated_mass_kg = _opt_float(data.get("calculated_mass_kg"))
    if "mass_diff_pct" in data:
        task.mass_diff_pct = _opt_float(data.get("mass_diff_pct"))

    for status_key in ("analyze_status", "sw_status", "qa_status"):
        val = data.get(status_key)
        if isinstance(val, str) and val.strip():
            setattr(task, status_key, val.strip())

    spec_obj = data.get("spec")
    if isinstance(spec_obj, dict):
        task.spec_json = json.dumps(spec_obj, indent=2, ensure_ascii=False)

    if "tags" in data:
        task.tags = normalize_task_tags(data.get("tags"), max_tags=20)
    if "manual_non_part" in data:
        task.manual_non_part = bool(data.get("manual_non_part"))

    qa_obj = data.get("qa")
    if isinstance(qa_obj, dict):
        q_status = qa_obj.get("status")
        if isinstance(q_status, str) and q_status.strip():
            task.qa_status = q_status.strip()
        if "score" in qa_obj:
            task.qa_score = _opt_int(qa_obj.get("score"))
        if "score_3d" in qa_obj:
            task.qa_3d_score = _opt_int(qa_obj.get("score_3d"))
        if "score_2d" in qa_obj:
            task.qa_2d_score = _opt_int(qa_obj.get("score_2d"))
        if "orig_dim_count" in qa_obj:
            task.qa_orig_dim_count = _opt_int(qa_obj.get("orig_dim_count"))
        if "gen_dim_count" in qa_obj:
            task.qa_gen_dim_count = _opt_int(qa_obj.get("gen_dim_count"))
        if isinstance(qa_obj.get("repair_round"), int) and not isinstance(qa_obj.get("repair_round"), bool):
            task.qa_repair_round = max(0, qa_obj["repair_round"])
        if isinstance(qa_obj.get("reannotate_round"), int) and not isinstance(qa_obj.get("reannotate_round"), bool):
            task.qa_reannotate_round = max(0, qa_obj["reannotate_round"])
        if isinstance(qa_obj.get("summary"), str):
            task.qa_summary = qa_obj["summary"]
        if isinstance(qa_obj.get("issues"), list):
            task.qa_issues_json = json.dumps(qa_obj["issues"], ensure_ascii=False)
        if isinstance(qa_obj.get("last_issues"), str):
            task.qa_last_issues = qa_obj["last_issues"]

    ai_obj = data.get("ai_usage")
    if isinstance(ai_obj, dict):
        for src_key, dst_attr in (
            ("input_tokens", "ai_input_tokens"),
            ("output_tokens", "ai_output_tokens"),
            ("thinking_tokens", "ai_thinking_tokens"),
            ("cache_read_tokens", "ai_cache_read_tokens"),
            ("total_tokens", "ai_total_tokens"),
            ("call_count", "ai_call_count"),
        ):
            ival = _opt_int(ai_obj.get(src_key))
            if ival is not None:
                setattr(task, dst_attr, max(0, ival))
        fval = _opt_float(ai_obj.get("elapsed_sec"))
        if fval is not None:
            task.ai_elapsed_sec = max(0.0, fval)
        if isinstance(ai_obj.get("model_used"), str):
            task.ai_model_used = ai_obj["model_used"]

    artifacts = data.get("artifacts")
    if isinstance(artifacts, dict):
        art_map = (
            ("sldprt", "part_path"),
            ("step", "step_path"),
            ("slddrw", "drawing_path"),
            ("pdf", "pdf_path"),
            ("dwg", "dwg_path"),
            ("preview_3d", "preview_3d_path"),
            ("preview_3d_back", "preview_3d_back_path"),
            ("preview_drw", "preview_drw_path"),
        )
        for art_key, dst_attr in art_map:
            if art_key in artifacts:
                resolved = _resolve_safe_artifact_path(layout.companion_dir, artifacts.get(art_key))
                setattr(task, dst_attr, resolved)

    return True


def sync_sidecars_for_tasks(tasks: Sequence[TaskRecord]) -> List[Tuple[str, str]]:
    """Best-effort batch write of sidecar JSON files; returns (source_path, err) warnings."""
    warnings: List[Tuple[str, str]] = []
    for task in tasks:
        src = (task.source_path or "").strip()
        if not src:
            continue
        ok, err = save_sidecar_json(task)
        if not ok:
            warnings.append((src, err))
    return warnings
