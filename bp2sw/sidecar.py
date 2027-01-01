"""In-place sidecar contract (.bp2sw.json) and collision-safe output layouts (zero Qt, zero mfg_quote)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

from .cad_ingest import ALL_SUPPORTED_EXTS

logger = logging.getLogger(__name__)

SIDECAR_SCHEMA_VERSION: str = "bp2sw.sidecar.v1"
SIDECAR_SUFFIX: str = ".bp2sw.json"
PREVIEW_DIR_NAME: str = ".preview"
OUTPUT_LAYOUTS: Tuple[str, ...] = ("per_file_folder", "flat_alongside")

_HASH_CHUNK_BYTES: int = 65536
_IGNORED_SCAN_DIRS: frozenset[str] = frozenset(
    {PREVIEW_DIR_NAME.lower(), ".bp2sw", ".git", "__pycache__", "_previews"}
)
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


class SidecarSourceInfo(BaseModel):
    filename: str
    rel_path_from_sidecar: str
    sha256: str
    rotation_deg: Literal[0, 90, 180, 270] = 0
    is_non_part: bool = False
    source_kind: str = ""
    vector_summary: str = ""
    title_block_attrs: Dict[str, str] = Field(default_factory=dict)


class SidecarArtifacts(BaseModel):
    part: str = ""
    step: str = ""
    drawing: str = ""
    pdf: str = ""
    dwg: str = ""
    stl_preview: str = ""
    preview_3d: str = ""
    preview_3d_back: str = ""
    preview_drw: str = ""
    upright_image: str = ""
    dxf: str = ""


class SidecarModelingInfo(BaseModel):
    status: str = ""
    calculated_mass_kg: float = 0.0
    theoretical_mass_kg: float = 0.0
    mass_diff_pct: Optional[float] = None
    custom_script: str = ""
    features: List[str] = Field(default_factory=list)
    failed_boss_count: int = 0
    failed_cut_count: int = 0
    failed_feature_details: List[str] = Field(default_factory=list)
    unconsumed_sketch_count: int = 0
    drawing_only: bool = False
    artifacts: SidecarArtifacts = Field(default_factory=SidecarArtifacts)


class SidecarQAInfo(BaseModel):
    status: str = ""
    score: Optional[int] = None
    geometry_3d_score: Optional[int] = None
    drawing_2d_score: Optional[int] = None
    orig_dim_count: Optional[int] = None
    gen_dim_count: Optional[int] = None
    summary: str = ""
    issues: List[Dict[str, Any]] = Field(default_factory=list)


class SidecarDocument(BaseModel):
    schema_version: str = SIDECAR_SCHEMA_VERSION
    output_layout: str = "per_file_folder"
    updated_at: str = ""
    source: SidecarSourceInfo
    spec: Optional[Dict[str, Any]] = None
    modeling: SidecarModelingInfo = Field(default_factory=SidecarModelingInfo)
    qa: SidecarQAInfo = Field(default_factory=SidecarQAInfo)
    notes: str = ""


@dataclass(frozen=True)
class LayoutTarget:
    layout: str
    out_dir: Path
    preview_dir: Path
    sidecar_path: Path
    part_path: Path
    step_path: Path
    drawing_path: Path
    pdf_path: Path
    dwg_path: Path
    stl_preview_path: Path
    preview_3d_path: Path
    preview_3d_back_path: Path
    preview_drw_path: Path
    upright_image_path: Path
    dxf_path: Path


@dataclass(frozen=True)
class ScannedBlueprintEntry:
    source_path: Path
    sidecar_path: Optional[Path] = None
    sidecar: Optional[SidecarDocument] = None
    freshness: Optional[Literal["fresh", "stale_source_modified", "missing_source"]] = None


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest using chunked 64 KiB reads."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _to_posix_rel(raw: str) -> str:
    return str(raw or "").replace("\\", "/")


def _normalize_sidecar_paths(doc: SidecarDocument) -> SidecarDocument:
    src_rel = _to_posix_rel(doc.source.rel_path_from_sidecar)
    art_updates = {
        field_name: _to_posix_rel(getattr(doc.modeling.artifacts, field_name))
        for field_name in _ARTIFACT_FIELDS
    }
    return doc.model_copy(
        update={
            "source": doc.source.model_copy(update={"rel_path_from_sidecar": src_rel}),
            "modeling": doc.modeling.model_copy(
                update={"artifacts": doc.modeling.artifacts.model_copy(update=art_updates)}
            ),
        }
    )


def _dir_matches_source(cand_dir: Path, source_name_lower: str) -> bool:
    """Return True if cand_dir is empty or its sidecar(s) exclusively belong to source_name_lower."""
    try:
        entries = list(cand_dir.iterdir())
    except OSError:
        return False
    if not entries:
        return True
    sidecars = [p for p in entries if p.is_file() and p.name.lower().endswith(SIDECAR_SUFFIX)]
    if not sidecars:
        return False
    matched_any = False
    for sc in sidecars:
        try:
            doc = read_sidecar(sc)
        except Exception:
            return False
        if doc.source.filename.lower() != source_name_lower:
            return False
        matched_any = True
    return matched_any


def _pick_per_file_folder(source_path: Path) -> Path:
    parent = source_path.parent
    stem = source_path.stem
    ext_slug = source_path.suffix.lstrip(".").lower() or "file"
    source_name_lower = source_path.name.lower()

    candidates: List[Path] = []
    if source_path.suffix:
        candidates.append(parent / stem)
    candidates.append(parent / f"{stem}_{ext_slug}")
    candidates.append(parent / f"{stem}_SW")

    for cand in candidates:
        if not cand.exists() and not cand.is_symlink():
            return cand
        if not cand.is_symlink() and cand.is_dir() and _dir_matches_source(cand, source_name_lower):
            return cand

    idx = 2
    while True:
        cand = parent / f"{stem}_SW{idx}"
        if not cand.exists() and not cand.is_symlink():
            return cand
        if not cand.is_symlink() and cand.is_dir() and _dir_matches_source(cand, source_name_lower):
            return cand
        idx += 1


def resolve_output_layout_paths(
    source_path: Path,
    layout: str = "per_file_folder",
) -> LayoutTarget:
    """Resolve sidecar, deliverable, and preview paths for a blueprint source file."""
    if layout not in OUTPUT_LAYOUTS:
        raise ValueError(f"不支持的输出布局: {layout!r}（可选: {OUTPUT_LAYOUTS}）")

    src = Path(source_path)
    stem = src.stem or src.name

    if layout == "per_file_folder":
        out_dir = _pick_per_file_folder(src)
        preview_dir = out_dir / PREVIEW_DIR_NAME
        return LayoutTarget(
            layout=layout,
            out_dir=out_dir,
            preview_dir=preview_dir,
            sidecar_path=out_dir / f"{stem}{SIDECAR_SUFFIX}",
            part_path=out_dir / f"{stem}.SLDPRT",
            step_path=out_dir / f"{stem}.STEP",
            drawing_path=out_dir / f"{stem}.SLDDRW",
            pdf_path=out_dir / f"{stem}.pdf",
            dwg_path=out_dir / f"{stem}.dwg",
            stl_preview_path=preview_dir / f"{stem}_preview.stl",
            preview_3d_path=preview_dir / f"{stem}_3d.png",
            preview_3d_back_path=preview_dir / f"{stem}_3d_back.png",
            preview_drw_path=preview_dir / f"{stem}_drw.png",
            upright_image_path=preview_dir / f"{stem}_upright.png",
            dxf_path=preview_dir / f"{stem}.dxf",
        )

    # flat_alongside: anti-overwrite _SW guard & source-filename-prefixed preview cache
    out_dir = src.parent
    preview_dir = out_dir / PREVIEW_DIR_NAME
    src_name_lower = src.name.lower()

    def _safe_deliverable(ext: str) -> Path:
        cand_name = f"{stem}{ext}"
        if cand_name.lower() == src_name_lower:
            return out_dir / f"{stem}_SW{ext}"
        return out_dir / cand_name

    prev_prefix = src.name
    return LayoutTarget(
        layout=layout,
        out_dir=out_dir,
        preview_dir=preview_dir,
        sidecar_path=out_dir / f"{src.name}{SIDECAR_SUFFIX}",
        part_path=_safe_deliverable(".SLDPRT"),
        step_path=_safe_deliverable(".STEP"),
        drawing_path=_safe_deliverable(".SLDDRW"),
        pdf_path=_safe_deliverable(".pdf"),
        dwg_path=_safe_deliverable(".dwg"),
        stl_preview_path=preview_dir / f"{prev_prefix}_preview.stl",
        preview_3d_path=preview_dir / f"{prev_prefix}_3d.png",
        preview_3d_back_path=preview_dir / f"{prev_prefix}_3d_back.png",
        preview_drw_path=preview_dir / f"{prev_prefix}_drw.png",
        upright_image_path=preview_dir / f"{prev_prefix}_upright.png",
        dxf_path=preview_dir / f"{prev_prefix}.dxf",
    )


def write_sidecar_atomic(sidecar_path: Path, doc: SidecarDocument) -> Path:
    """Atomically write UTF-8 sidecar JSON via sibling temp file + os.replace."""
    target = Path(sidecar_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = _normalize_sidecar_paths(doc)
    if not normalized.updated_at:
        normalized = normalized.model_copy(
            update={"updated_at": datetime.now(timezone.utc).isoformat()}
        )
    payload = json.dumps(normalized.model_dump(mode="json"), ensure_ascii=False, indent=2)
    tmp_path = (
        target.parent
        / f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def read_sidecar(sidecar_path: Path) -> SidecarDocument:
    """Read and validate a .bp2sw.json sidecar document."""
    target = Path(sidecar_path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Sidecar JSON 必须是对象: {target}")
    doc = SidecarDocument.model_validate(raw)
    if doc.schema_version != SIDECAR_SCHEMA_VERSION:
        raise ValueError(
            f"不支持的 sidecar schema_version: {doc.schema_version!r} (期望 {SIDECAR_SCHEMA_VERSION!r})"
        )
    return doc


def find_sidecar_for_source(source_path: Path) -> Optional[Path]:
    """Locate an existing sidecar file matching source_path in flat_alongside or per_file_folder layout."""
    src = Path(source_path)
    parent = src.parent
    src_name_lower = src.name.lower()

    flat_cand = parent / f"{src.name}{SIDECAR_SUFFIX}"
    if flat_cand.is_file():
        try:
            doc = read_sidecar(flat_cand)
            if doc.source.filename.lower() == src_name_lower:
                return flat_cand
        except Exception:
            pass

    if not parent.is_dir():
        return None

    stem = src.stem or src.name
    ext_slug = src.suffix.lstrip(".").lower() or "file"
    folder_candidates: List[Path] = []
    if src.suffix:
        folder_candidates.append(parent / stem)
    folder_candidates.append(parent / f"{stem}_{ext_slug}")
    folder_candidates.append(parent / f"{stem}_SW")

    seen_dirs: Set[str] = set()
    for folder in folder_candidates:
        seen_dirs.add(os.path.normcase(str(folder)))
        found = _find_matching_sidecar_in_dir(folder, src_name_lower)
        if found is not None:
            return found

    prefix_sw = f"{stem}_sw".lower()
    for child in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
        if os.path.normcase(str(child)) in seen_dirs:
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        if child.name.lower().startswith(prefix_sw):
            found = _find_matching_sidecar_in_dir(child, src_name_lower)
            if found is not None:
                return found
    return None


def _find_matching_sidecar_in_dir(folder: Path, src_name_lower: str) -> Optional[Path]:
    if folder.is_symlink() or not folder.is_dir():
        return None
    for entry in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_file() and entry.name.lower().endswith(SIDECAR_SUFFIX):
            try:
                doc = read_sidecar(entry)
            except Exception:
                continue
            if doc.source.filename.lower() == src_name_lower:
                return entry
    return None


def _resolve_contained_source_path(
    sidecar_path: Path,
    doc: SidecarDocument,
    *,
    root_dir: Optional[Path] = None,
) -> Path:
    """Resolve source.rel_path_from_sidecar safely against sidecar_path.parent and optional root_dir."""
    raw_rel = str(doc.source.rel_path_from_sidecar or "").strip()
    if not raw_rel or "\x00" in raw_rel:
        raise ValueError("Sidecar source.rel_path_from_sidecar 为空或包含 NUL 字符")
    if (
        raw_rel.startswith(("/", "\\"))
        or PurePosixPath(raw_rel).is_absolute()
        or PureWindowsPath(raw_rel).is_absolute()
        or bool(PureWindowsPath(raw_rel).drive)
    ):
        raise ValueError(f"Sidecar source.rel_path_from_sidecar 不允许使用绝对路径: {raw_rel!r}")

    posix_rel = raw_rel.replace("\\", "/")
    parts = [p for p in posix_rel.split("/") if p and p != "."]
    if not parts:
        raise ValueError(f"Sidecar source.rel_path_from_sidecar 无效: {raw_rel!r}")

    sc_dir = sidecar_path.parent.resolve()
    if doc.output_layout == "per_file_folder":
        if parts.count("..") > 1 or (".." in parts and parts[0] != ".."):
            raise ValueError(f"per_file_folder 布局禁止越级路径穿越: {raw_rel!r}")
        allowed_root = sc_dir.parent.resolve()
    elif doc.output_layout == "flat_alongside":
        if ".." in parts:
            raise ValueError(f"flat_alongside 布局禁止父目录跳转: {raw_rel!r}")
        allowed_root = sc_dir
    else:
        raise ValueError(f"未知的 output_layout: {doc.output_layout!r}")

    candidate = (sc_dir / PurePosixPath(*parts)).resolve()
    if not candidate.is_relative_to(allowed_root):
        raise ValueError(f"Sidecar 源文件路径越界（可能为符号链接逃逸）: {raw_rel!r}")
    if root_dir is not None and not candidate.is_relative_to(root_dir.resolve()):
        raise ValueError(f"Sidecar 源文件路径越出扫描根目录: {raw_rel!r}")
    return candidate


def verify_sidecar_freshness(
    sidecar_path: Path,
    doc: Optional[SidecarDocument] = None,
) -> Literal["fresh", "stale_source_modified", "missing_source"]:
    """Verify whether the sidecar's recorded source SHA-256 still matches the file on disk."""
    sc = Path(sidecar_path)
    loaded = doc if doc is not None else read_sidecar(sc)
    src_path = _resolve_contained_source_path(sc, loaded)
    if not src_path.is_file():
        return "missing_source"
    actual_sha = compute_file_sha256(src_path)
    if actual_sha.lower() != str(loaded.source.sha256 or "").strip().lower():
        return "stale_source_modified"
    return "fresh"


def _resolve_artifact_path_safe(sc_dir: Path, rel_path: str) -> Optional[Path]:
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        return None
    if PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute() or PureWindowsPath(raw).drive:
        return None
    parts = [p for p in raw.replace("\\", "/").split("/") if p and p != "."]
    if not parts or ".." in parts:
        return None
    try:
        resolved = (sc_dir / PurePosixPath(*parts)).resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(sc_dir):
        return None
    return resolved


def scan_blueprints_with_sidecars(
    root_dir: Path,
    *,
    recursive: bool = True,
) -> List[ScannedBlueprintEntry]:
    """Scan blueprints under root_dir, attaching sidecars and excluding generated outputs."""
    root = Path(root_dir)
    if not root.is_dir():
        return []

    def _iter_files() -> List[Path]:
        collected: List[Path] = []
        if not recursive:
            for item in root.iterdir():
                if item.is_file():
                    collected.append(item)
            return collected
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in sorted(dirnames) if d.lower() not in _IGNORED_SCAN_DIRS
            ]
            base = Path(dirpath)
            for fname in sorted(filenames):
                collected.append(base / fname)
        return collected

    all_files = _iter_files()
    root_resolved = root.resolve()
    excluded_files: Set[str] = set()
    excluded_dirs: Set[str] = set()
    sidecar_by_source: Dict[str, Tuple[Path, SidecarDocument, Literal["fresh", "stale_source_modified", "missing_source"]]] = {}

    for fpath in all_files:
        if not fpath.name.lower().endswith(SIDECAR_SUFFIX):
            continue
        if fpath.is_symlink():
            logger.warning("Skipping symlinked sidecar %s", fpath)
            continue
        try:
            if not fpath.resolve().is_relative_to(root_resolved):
                logger.warning("Skipping out-of-root sidecar %s", fpath)
                continue
            doc = read_sidecar(fpath)
        except Exception as exc:
            logger.warning("Skipping invalid sidecar %s: %s", fpath, exc)
            continue

        sc_dir = fpath.parent.resolve()
        try:
            src_resolved = _resolve_contained_source_path(fpath, doc, root_dir=root_resolved)
            freshness = (
                "missing_source"
                if not src_resolved.is_file()
                else (
                    "fresh"
                    if compute_file_sha256(src_resolved).lower() == doc.source.sha256.lower()
                    else "stale_source_modified"
                )
            )
            src_key = os.path.normcase(str(src_resolved))
            sidecar_by_source[src_key] = (fpath, doc, freshness)
            if (
                doc.output_layout == "per_file_folder"
                and src_resolved.parent.resolve() != sc_dir
                and sc_dir != root_resolved
                and sc_dir.is_relative_to(root_resolved)
            ):
                excluded_dirs.add(os.path.normcase(str(sc_dir)))
        except ValueError as exc:
            logger.warning("Skipping unsafe source path in sidecar %s: %s", fpath, exc)
            continue

        for field_name in _ARTIFACT_FIELDS:
            rel_art = getattr(doc.modeling.artifacts, field_name, "")
            art_path = _resolve_artifact_path_safe(sc_dir, rel_art)
            if art_path is not None:
                excluded_files.add(os.path.normcase(str(art_path)))

    # Also detect sibling *_SW.pdf / *_SW.dwg matched to a non-_SW sibling source
    source_stems_by_dir: Dict[str, Set[str]] = {}
    for fpath in all_files:
        if fpath.suffix.lower() in ALL_SUPPORTED_EXTS and not fpath.stem.lower().endswith("_sw"):
            dir_key = os.path.normcase(str(fpath.parent.resolve()))
            source_stems_by_dir.setdefault(dir_key, set()).add(fpath.stem.lower())

    entries: List[ScannedBlueprintEntry] = []
    for fpath in sorted(all_files, key=lambda p: str(p).lower()):
        if fpath.suffix.lower() not in ALL_SUPPORTED_EXTS:
            continue
        parent_key = os.path.normcase(str(fpath.parent.resolve()))
        if any(parent_key == ex or parent_key.startswith(ex + os.sep) for ex in excluded_dirs):
            continue
        file_key = os.path.normcase(str(fpath.resolve()))
        if file_key in excluded_files:
            continue
        stem_lower = fpath.stem.lower()
        if (
            fpath.suffix.lower() in (".pdf", ".dwg")
            and stem_lower.endswith("_sw")
            and stem_lower[:-3] in source_stems_by_dir.get(parent_key, set())
        ):
            continue

        matched = sidecar_by_source.get(file_key)
        if matched is not None:
            sc_path, doc, freshness = matched
            entries.append(
                ScannedBlueprintEntry(
                    source_path=fpath,
                    sidecar_path=sc_path,
                    sidecar=doc,
                    freshness=freshness,
                )
            )
        else:
            entries.append(ScannedBlueprintEntry(source_path=fpath))
    return entries
