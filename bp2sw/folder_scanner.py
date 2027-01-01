"""Multi-folder / subfolder tree scanner, junk filter, and format deduplicator."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .cad_ingest import ALL_SUPPORTED_EXTS, FORMAT_PRIORITY
from .excel_tracker import guess_drawing_no_from_filename, normalize_drawing_no
from .project_store import EXCLUDED_DIR_NAME
from .sidecar_store import PREVIEW_DIR_NAME, SIDECAR_SUFFIX, is_companion_output_dir

IGNORED_DIR_NAMES: FrozenSet[str] = frozenset(
    {
        "__macosx",
        ".git",
        ".svn",
        ".hg",
        ".venv",
        "venv",
        "__pycache__",
        "_cad_cache",
        "_previews",
        PREVIEW_DIR_NAME.lower(),
        "_antigravity_bridge",
        "_backups",
        ".bp2sw_backups",
        EXCLUDED_DIR_NAME.lower(),
        "99_重复隔离区_quarantine",
        "_重复隔离区_quarantine",
        "99_回收站_trash",
        "_回收站_trash",
    }
)

FORMAT_GROUPS: Dict[str, FrozenSet[str]] = {
    "cad": frozenset({".dwg", ".dxf"}),
    "wmf": frozenset({".wmf", ".emf"}),
    "image": frozenset({".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}),
    "doc": frozenset({".pdf", ".dwf", ".dwfx"}),
}

FORMAT_GROUP_LABELS: Dict[str, str] = {
    "cad": "DWG / DXF",
    "wmf": "WMF / EMF",
    "image": "图片",
    "doc": "PDF / DWF",
}

_EXT_TO_GROUP: Dict[str, str] = {
    ext: group for group, exts in FORMAT_GROUPS.items() for ext in exts
}

_BOM_KEYWORDS: Tuple[str, ...] = ("BOM", "清单", "明细", "零件表")


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_same_or_inside(path: str, ancestor: str) -> bool:
    p_norm = _norm_key(path)
    a_norm = _norm_key(ancestor)
    try:
        return os.path.commonpath([p_norm, a_norm]) == a_norm
    except ValueError:
        return False


def is_ignored_dir_name(name: str) -> bool:
    """Return True for archive metadata, VCS, venv, cache, or dot-prefixed dirs."""
    if not name:
        return True
    low = name.lower()
    if low in IGNORED_DIR_NAMES:
        return True
    if name.startswith(".") and name not in (".", ".."):
        return True
    return False


_IGNORED_EXACT_FILES: FrozenSet[str] = frozenset(
    {
        ".ds_store",
        ".bp2sw_folder.json",
        ".bp2sw_project.db",
        ".bp2sw_project.db-wal",
        ".bp2sw_project.db-shm",
        ".bp2sw_project.db-journal",
        ".bp2sw_icon.ico",
        "desktop.ini",
    }
)

_IGNORED_FILE_SUFFIXES: Tuple[str, ...] = (
    ".bp2sw.db",
    ".bp2sw.db-wal",
    ".bp2sw.db-shm",
    ".bp2sw.db-journal",
    SIDECAR_SUFFIX,
)


def is_ignored_file_name(filename: str) -> bool:
    """Return True for AppleDouble, Office lock, OS thumbnail, project metadata, or upscaled preview files."""
    if not filename:
        return True
    if filename.startswith("._") or filename.startswith("~$"):
        return True
    low = filename.lower()
    if low in _IGNORED_EXACT_FILES or low.endswith(_IGNORED_FILE_SUFFIXES):
        return True
    if low.startswith("thumbs") or "gigapixel" in low:
        return True
    return False


def is_bom_xlsx_name(filename: str) -> bool:
    """Return True if filename looks like a BOM/parts-list Excel workbook."""
    if is_ignored_file_name(filename):
        return False
    if not filename.lower().endswith(".xlsx"):
        return False
    if "进度表" in filename:
        return False
    up = filename.upper()
    return any(k in up for k in _BOM_KEYWORDS)


def format_group_for_ext(ext: str) -> Optional[str]:
    """Map a file extension (with or without leading dot) to its format group key."""
    if not ext:
        return None
    normalized = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    return _EXT_TO_GROUP.get(normalized)


def compute_source_group(filepath: str, root_folders: Sequence[str]) -> str:
    """Compute a concise POSIX-style relative group label for a blueprint path."""
    parent_path = Path(os.path.abspath(filepath)).parent
    best_root: Optional[str] = None
    best_depth = -1

    for raw_root in root_folders:
        if not raw_root:
            continue
        abs_root = os.path.abspath(raw_root)
        if _is_same_or_inside(str(parent_path), abs_root):
            depth = len(_norm_key(abs_root))
            if depth > best_depth:
                best_depth = depth
                best_root = abs_root

    if best_root is None:
        return parent_path.name

    root_name = Path(best_root).name or best_root
    try:
        rel = os.path.relpath(str(parent_path), best_root)
    except ValueError:
        return parent_path.name

    if len(root_folders) == 1:
        if rel == ".":
            return root_name
        parts = Path(rel).parts
        if len(parts) > 1 and parts[0].lower() == root_name.lower():
            parts = parts[1:]
        return "/".join(parts)

    if rel == ".":
        return root_name
    return f"{root_name}/{'/'.join(Path(rel).parts)}"


@dataclass
class ScannedFile:
    path: str
    ext: str
    format_group: str
    dir_path: str
    root_folder: str
    source_group: str
    stem_norm: str
    priority: int


def _dedup_dir_files(
    files: Sequence[ScannedFile],
    enabled_groups: Optional[Set[str]],
) -> List[ScannedFile]:
    """Filter by enabled format groups first, then deduplicate same-dir stems by lowest priority."""
    best_by_stem: Dict[str, ScannedFile] = {}
    order: List[str] = []
    for f in files:
        if enabled_groups is not None and f.format_group not in enabled_groups:
            continue
        if f.stem_norm not in best_by_stem:
            best_by_stem[f.stem_norm] = f
            order.append(f.stem_norm)
        elif f.priority < best_by_stem[f.stem_norm].priority:
            best_by_stem[f.stem_norm] = f
    return [best_by_stem[s] for s in order]


@dataclass
class ScannedFolderNode:
    path: str
    name: str
    root_folder: str
    rel_path: str
    files: List[ScannedFile] = field(default_factory=list)
    children: List[ScannedFolderNode] = field(default_factory=list)
    bom_files: List[str] = field(default_factory=list)

    def direct_files(self, enabled_groups: Optional[Set[str]] = None) -> List[ScannedFile]:
        return _dedup_dir_files(self.files, enabled_groups)

    def total_files(self, enabled_groups: Optional[Set[str]] = None) -> int:
        direct = len(self.direct_files(enabled_groups))
        return direct + sum(child.total_files(enabled_groups) for child in self.children)

    def ext_counts(self, enabled_groups: Optional[Set[str]] = None) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for f in self.direct_files(enabled_groups):
            counts[f.ext] = counts.get(f.ext, 0) + 1
        for child in self.children:
            for ext, cnt in child.ext_counts(enabled_groups).items():
                counts[ext] = counts.get(ext, 0) + cnt
        return counts

    def iter_files(self, enabled_groups: Optional[Set[str]] = None) -> List[ScannedFile]:
        out = self.direct_files(enabled_groups)
        for child in self.children:
            out.extend(child.iter_files(enabled_groups))
        return out


@dataclass
class MultiFolderScanResult:
    roots: List[ScannedFolderNode] = field(default_factory=list)
    bom_candidates: List[str] = field(default_factory=list)
    skipped_junk_dirs: int = 0
    skipped_junk_files: int = 0
    duplicate_same_dir_skipped: int = 0


def normalize_root_folders(folders: Sequence[str]) -> List[str]:
    """Keep existing directories, deduplicate paths, and drop folders nested inside another root."""
    unique: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for raw in folders:
        if not raw:
            continue
        abs_p = os.path.abspath(raw)
        if not os.path.isdir(abs_p):
            continue
        key = _norm_key(abs_p)
        if key not in seen:
            seen.add(key)
            unique.append((key, abs_p))

    kept: List[str] = []
    for key_i, path_i in unique:
        nested = False
        for key_j, path_j in unique:
            if key_i == key_j:
                continue
            if _is_same_or_inside(path_i, path_j):
                nested = True
                break
        if not nested:
            kept.append(path_i)
    return kept


def _dedup_paths_preserve_order(paths: Sequence[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for p in paths:
        key = _norm_key(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _build_pruned_subtree(
    dir_path: str,
    root_folder: str,
    files_by_dir: Dict[str, List[ScannedFile]],
    subdirs_by_dir: Dict[str, List[str]],
    boms_by_dir: Dict[str, List[str]],
) -> Optional[ScannedFolderNode]:
    dir_key = _norm_key(dir_path)
    direct_files = files_by_dir.get(dir_key, [])
    direct_boms = boms_by_dir.get(dir_key, [])

    pruned_children: List[ScannedFolderNode] = []
    for sub in subdirs_by_dir.get(dir_key, []):
        node = _build_pruned_subtree(sub, root_folder, files_by_dir, subdirs_by_dir, boms_by_dir)
        if node is not None:
            pruned_children.append(node)

    if not direct_files and not pruned_children:
        return None

    try:
        rel_raw = os.path.relpath(dir_path, root_folder)
    except ValueError:
        rel_raw = "."
    rel_path = "" if rel_raw == "." else Path(rel_raw).as_posix()
    name = Path(dir_path).name or dir_path

    return ScannedFolderNode(
        path=dir_path,
        name=name,
        root_folder=root_folder,
        rel_path=rel_path,
        files=list(direct_files),
        children=pruned_children,
        bom_files=list(direct_boms),
    )


def scan_folders(folders: Sequence[str]) -> MultiFolderScanResult:
    """Recursively scan one or more folders into a pruned tree with junk & same-dir dedup."""
    roots_norm = normalize_root_folders(folders)
    skipped_junk_dirs = 0
    skipped_junk_files = 0
    duplicate_same_dir_skipped = 0

    preferred_boms: List[str] = []
    fallback_boms: List[str] = []
    root_nodes: List[ScannedFolderNode] = []

    for root in roots_norm:
        files_by_dir: Dict[str, List[ScannedFile]] = {}
        subdirs_by_dir: Dict[str, List[str]] = {}
        boms_by_dir: Dict[str, List[str]] = {}

        for cur_dir, dirnames, filenames in os.walk(root):
            kept_dirs: List[str] = []
            for d in sorted(dirnames):
                if is_ignored_dir_name(d) or is_companion_output_dir(os.path.join(cur_dir, d)):
                    skipped_junk_dirs += 1
                else:
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            cur_key = _norm_key(cur_dir)
            subdirs_by_dir[cur_key] = [os.path.join(cur_dir, d) for d in kept_dirs]

            dir_candidates: List[ScannedFile] = []
            unique_stems: Set[str] = set()
            dir_boms: List[str] = []

            for fn in sorted(filenames):
                if is_ignored_file_name(fn):
                    skipped_junk_files += 1
                    continue
                full = os.path.abspath(os.path.join(cur_dir, fn))
                ext = Path(fn).suffix.lower()

                if ext == ".xlsx" and "进度表" not in fn:
                    if is_bom_xlsx_name(fn):
                        preferred_boms.append(full)
                        dir_boms.append(full)
                    else:
                        fallback_boms.append(full)
                        dir_boms.append(full)

                if ext not in ALL_SUPPORTED_EXTS:
                    continue
                fmt_group = format_group_for_ext(ext)
                if fmt_group is None:
                    continue

                stem_norm = Path(fn).stem.lower()
                prio = FORMAT_PRIORITY.get(ext, 99)
                candidate = ScannedFile(
                    path=full,
                    ext=ext,
                    format_group=fmt_group,
                    dir_path=os.path.abspath(cur_dir),
                    root_folder=root,
                    source_group=compute_source_group(full, roots_norm),
                    stem_norm=stem_norm,
                    priority=prio,
                )
                dir_candidates.append(candidate)
                unique_stems.add(stem_norm)

            if dir_candidates:
                duplicate_same_dir_skipped += len(dir_candidates) - len(unique_stems)
                files_by_dir[cur_key] = dir_candidates
            if dir_boms:
                boms_by_dir[cur_key] = dir_boms

        tree_node = _build_pruned_subtree(root, root, files_by_dir, subdirs_by_dir, boms_by_dir)
        if tree_node is not None:
            root_nodes.append(tree_node)

    if not preferred_boms and not fallback_boms:
        for root in roots_norm:
            parent_dir = Path(root).parent
            for probe_dir in (parent_dir, parent_dir / "A4"):
                if not probe_dir.is_dir():
                    continue
                try:
                    entries = sorted(probe_dir.glob("*.xlsx"))
                except OSError:
                    continue
                for cand in entries:
                    if is_ignored_file_name(cand.name) or "进度表" in cand.name:
                        continue
                    full = os.path.abspath(str(cand))
                    if is_bom_xlsx_name(cand.name):
                        preferred_boms.append(full)
                    else:
                        fallback_boms.append(full)

    bom_candidates = _dedup_paths_preserve_order(preferred_boms + fallback_boms)
    return MultiFolderScanResult(
        roots=root_nodes,
        bom_candidates=bom_candidates,
        skipped_junk_dirs=skipped_junk_dirs,
        skipped_junk_files=skipped_junk_files,
        duplicate_same_dir_skipped=duplicate_same_dir_skipped,
    )


def collect_selected_files(
    roots: Sequence[ScannedFolderNode],
    selected_dir_keys: Set[str],
    *,
    enabled_groups: Optional[Set[str]] = None,
    dedup_across_folders: bool = False,
) -> Tuple[List[ScannedFile], int]:
    """Collect files from selected folder nodes, optionally deduplicating by drawing number."""
    collected: List[ScannedFile] = []

    def _visit(node: ScannedFolderNode) -> None:
        if _norm_key(node.path) in selected_dir_keys:
            collected.extend(_dedup_dir_files(node.files, enabled_groups))
        for child in node.children:
            _visit(child)

    for root in roots:
        _visit(root)

    if not dedup_across_folders:
        return collected, 0

    kept: List[ScannedFile] = []
    removed = 0
    best_idx_by_key: Dict[str, int] = {}
    for f in collected:
        key = normalize_drawing_no(guess_drawing_no_from_filename(f.path))
        if not key:
            kept.append(f)
            continue
        if key not in best_idx_by_key:
            best_idx_by_key[key] = len(kept)
            kept.append(f)
        else:
            removed += 1
            idx = best_idx_by_key[key]
            if f.priority < kept[idx].priority:
                kept[idx] = f
    return kept, removed
