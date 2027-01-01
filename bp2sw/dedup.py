"""Headless 3-tier drawing deduplication, disk-model dedup, and reversible quarantine utilities."""

from __future__ import annotations

import datetime
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Literal, Optional, Sequence, Set, Tuple

from .config import atomic_write_text, canonicalize_path
from .excel_tracker import (
    guess_drawing_no_from_filename,
    is_placeholder_drawing_no,
    normalize_drawing_no,
)
from .project_store import EXCLUDED_DIR_NAME
from .schemas import TaskRecord, is_qa_passed, normalize_task_tags

logger = logging.getLogger(__name__)

MatchTier = Literal["exact_md5", "same_drawing_no", "same_filename"]
DiskMatchTier = Literal["exact_md5", "same_drawing_no"]
QuarantineCategory = Literal["source_drawing", "model_3d_or_drawing"]

DUPLICATE_TAG: str = "重复图纸"

PACKAGE_QUARANTINE_DIR_NAME: str = "99_重复隔离区_Quarantine"
FOLDER_QUARANTINE_DIR_NAME: str = "_重复隔离区_Quarantine"
QUARANTINE_MANIFEST_NAME: str = "quarantine_manifest.json"
QUARANTINE_MANIFEST_SCHEMA_VERSION: str = "1.0"

PACKAGE_TRASH_DIR_NAME: str = "99_回收站_Trash"
FOLDER_TRASH_DIR_NAME: str = "_回收站_Trash"
TRASH_MANIFEST_NAME: str = "trash_manifest.json"
DISK_MODEL_EXTENSIONS: Tuple[str, ...] = (".sldprt", ".step", ".stp", ".slddrw", ".pdf", ".dwg")

_PACKAGE_PRUNE_BOUNDARY_SUBDIRS: Tuple[str, ...] = (
    "00_原始图纸_Sources",
    "01_零件_Parts",
    "03_工程图_Drawings",
)
_PACKAGE_PROTECTED_TOP_SUBDIRS: FrozenSet[str] = frozenset(
    {
        "00_原始图纸_sources",
        "00_图纸解析规格_specs",
        "00_bom",
        "01_零件_parts",
        "03_工程图_drawings",
        "04_工艺与报价_cost",
        EXCLUDED_DIR_NAME.lower(),
        PACKAGE_QUARANTINE_DIR_NAME.lower(),
        PACKAGE_TRASH_DIR_NAME.lower(),
    }
)

_DISK_MODEL_EXT_SET: FrozenSet[str] = frozenset(DISK_MODEL_EXTENSIONS)
_QUARANTINE_SOURCES_SUBDIR: str = "00_原始图纸_Sources"
_QUARANTINE_MODELS_SUBDIR: str = "01_重复3D与工程图_Models"
_MD5_CHUNK_SIZE: int = 1024 * 1024  # 1 MiB streaming buffer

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

_MODEL_ARTIFACT_ATTRS: Tuple[str, ...] = (
    "part_path",
    "step_path",
    "drawing_path",
    "pdf_path",
    "dwg_path",
    "preview_3d_path",
    "preview_drw_path",
)

_TASK_MODEL_REF_ATTRS: Tuple[str, ...] = (
    "part_path",
    "step_path",
    "drawing_path",
    "pdf_path",
    "dwg_path",
)

_TASK_SOURCE_INPUT_ATTRS: Tuple[str, ...] = (
    "source_path",
    "image_path",
    "dxf_path",
    "part_crop_path",
)

_DISK_SCAN_SKIP_DIRS: FrozenSet[str] = frozenset(
    {
        PACKAGE_QUARANTINE_DIR_NAME.lower(),
        FOLDER_QUARANTINE_DIR_NAME.lower(),
        PACKAGE_TRASH_DIR_NAME.lower(),
        FOLDER_TRASH_DIR_NAME.lower(),
        EXCLUDED_DIR_NAME.lower(),
        "00_原始图纸_sources",
        "00_图纸解析规格_specs",
        "00_bom",
        ".backups",
        ".bp2sw_backups",
        "_backups",
        "_antigravity_bridge",
        "_cad_cache",
        "_previews",
        "_db_cache",
        "__pycache__",
        ".git",
        ".svn",
        ".hg",
        ".venv",
        "venv",
        "__macosx",
    }
)

_TEMP_SUBFOLDER_TOKENS: Tuple[str, ...] = (
    "新建文件夹",
    "副本",
    "copy",
    "backup",
    "temp",
    "tmp",
    "old",
    "bak",
)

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
_UNSAFE_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

MATCH_TIER_LABELS: Dict[MatchTier, str] = {
    "exact_md5": "完全相同文件 (MD5)",
    "same_drawing_no": "相同图号",
    "same_filename": "同名图纸文件",
}

_SOURCE_PRECISION_RANKS: Dict[str, int] = {
    "dwg": 4,
    "dxf": 4,
    "pdf": 3,
    "dwf": 3,
    "dwfx": 3,
    "wmf": 2,
    "emf": 2,
}

_IGNORED_DRAWING_NO_TOKENS: FrozenSet[str] = frozenset(
    {
        "UNREADABLE",
        "DEMO",
        "UNKNOWN",
        "PART",
        "SHEET",
        "A3",
        "A4",
        "DWG",
        "DXF",
        "PDF",
        "NONE",
        "NULL",
    }
)

_GENERIC_FILENAME_STEMS: FrozenSet[str] = frozenset(
    {
        "scan",
        "image",
        "img",
        "page",
        "untitled",
        "drawing",
        "part",
    }
)


@dataclass
class DuplicateGroup:
    """One cluster of duplicate blueprint tasks sharing a match criterion."""

    group_id: str
    match_tier: MatchTier
    match_label: str
    match_key: str
    canonical_task_id: str
    member_task_ids: List[str]
    duplicate_task_ids: List[str]


@dataclass
class DuplicateReport:
    """Aggregated 3-tier deduplication result across a task list."""

    groups: List[DuplicateGroup] = field(default_factory=list)
    duplicate_task_ids: Set[str] = field(default_factory=set)
    all_involved_task_ids: Set[str] = field(default_factory=set)

    @property
    def exact_group_count(self) -> int:
        return sum(1 for g in self.groups if g.match_tier == "exact_md5")

    @property
    def drawing_no_group_count(self) -> int:
        return sum(1 for g in self.groups if g.match_tier == "same_drawing_no")

    @property
    def filename_group_count(self) -> int:
        return sum(1 for g in self.groups if g.match_tier == "same_filename")

    @property
    def total_duplicate_copies(self) -> int:
        return len(self.duplicate_task_ids)

    def summary_line(self) -> str:
        if not self.groups:
            return "未发现疑似重复图纸"
        parts: List[str] = []
        if self.exact_group_count:
            parts.append(f"完全相同文件 {self.exact_group_count} 组")
        if self.drawing_no_group_count:
            parts.append(f"相同图号 {self.drawing_no_group_count} 组")
        if self.filename_group_count:
            parts.append(f"同名文件 {self.filename_group_count} 组")
        detail = f"（{'、'.join(parts)}）" if parts else ""
        return f"共发现 {len(self.groups)} 组疑似重复图纸{detail}，含 {self.total_duplicate_copies} 份重复副本"


def _has_completed_sw_artifacts(task: TaskRecord) -> bool:
    return any(
        bool(p) and os.path.exists(p)
        for p in (task.part_path, task.step_path, task.drawing_path, task.pdf_path, task.dwg_path)
    )


def _has_valid_spec_for_ranking(task: TaskRecord) -> bool:
    spec = task.get_spec()
    if spec is None:
        return False
    if (spec.drawing_number or "").strip().upper().startswith("UNREADABLE"):
        return False
    if spec.category == "custom_script" and not (task.custom_script or "").strip():
        return False
    return True


def _source_precision_rank(task: TaskRecord) -> int:
    kind = (task.source_kind or "").strip().lower().lstrip(".")
    if kind and kind != "image":
        return _SOURCE_PRECISION_RANKS.get(kind, 1)
    primary_path = (task.source_path or task.image_path or "").strip()
    if primary_path:
        ext = Path(primary_path).suffix.lower().lstrip(".")
        if ext in _SOURCE_PRECISION_RANKS:
            return _SOURCE_PRECISION_RANKS[ext]
    return 1


def pick_canonical_task(tasks: Sequence[TaskRecord]) -> TaskRecord:
    """Deterministically pick the highest-value master task to preserve in a duplicate group."""
    if not tasks:
        raise ValueError("tasks must not be empty")

    best_task = tasks[0]
    best_key: Tuple[int, int, int, int, int, int] | None = None
    for idx, t in enumerate(tasks):
        sw_done = t.sw_status == "完成" and _has_completed_sw_artifacts(t)
        sw_qa_done = sw_done and is_qa_passed(t.qa_status)
        valid_spec = _has_valid_spec_for_ranking(t)
        precision = _source_precision_rank(t)
        meta_score = int(bool((t.part_name or "").strip())) + int(t.bom_weight_kg is not None)
        key = (
            1 if sw_qa_done else 0,
            1 if sw_done else 0,
            1 if valid_spec else 0,
            precision,
            meta_score,
            -idx,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_task = t
    return best_task


def _extract_valid_drawing_no_key(task: TaskRecord) -> str:
    raw = (task.drawing_number or "").strip()
    if not raw or is_placeholder_drawing_no(raw):
        return ""
    raw_up = raw.upper()
    if raw_up.startswith("UNREADABLE") or raw_up in _IGNORED_DRAWING_NO_TOKENS:
        return ""
    norm = normalize_drawing_no(raw)
    if len(norm) < 2 or is_placeholder_drawing_no(norm):
        return ""
    if norm.startswith("UNREADABLE") or norm in _IGNORED_DRAWING_NO_TOKENS:
        return ""
    return norm


def _extract_valid_filename_stem(task: TaskRecord) -> str:
    raw_path = (task.source_path or task.image_path or "").strip()
    if not raw_path:
        return ""
    stem = Path(raw_path).stem.strip().lower()
    if len(stem) < 3 or stem in _GENERIC_FILENAME_STEMS:
        return ""
    return stem


def _make_group(
    group_index: int,
    match_tier: MatchTier,
    match_key: str,
    members: Sequence[TaskRecord],
) -> DuplicateGroup:
    canonical = pick_canonical_task(members)
    ordered_member_ids = [canonical.task_id] + [
        t.task_id for t in members if t.task_id != canonical.task_id
    ]
    duplicate_ids = [tid for tid in ordered_member_ids if tid != canonical.task_id]
    return DuplicateGroup(
        group_id=f"{match_tier}_{group_index:03d}",
        match_tier=match_tier,
        match_label=MATCH_TIER_LABELS[match_tier],
        match_key=match_key,
        canonical_task_id=canonical.task_id,
        member_task_ids=ordered_member_ids,
        duplicate_task_ids=duplicate_ids,
    )


def find_duplicate_tasks(tasks: Sequence[TaskRecord]) -> DuplicateReport:
    """Detect duplicate drawings across 3 tiers without double-counting any duplicate task ID."""
    if len(tasks) < 2:
        return DuplicateReport()

    groups: List[DuplicateGroup] = []
    assigned_duplicate_ids: Set[str] = set()
    all_involved_ids: Set[str] = set()
    group_counter = 0

    # Tier 1: exact_md5 (non-empty lowercase MD5 with len >= 16)
    by_md5: Dict[str, List[TaskRecord]] = {}
    for t in tasks:
        md5 = (t.file_md5 or "").strip().lower()
        if len(md5) >= 16:
            by_md5.setdefault(md5, []).append(t)

    for md5_key, members in by_md5.items():
        if len(members) < 2:
            continue
        group_counter += 1
        grp = _make_group(group_counter, "exact_md5", md5_key, members)
        groups.append(grp)
        assigned_duplicate_ids.update(grp.duplicate_task_ids)
        all_involved_ids.update(grp.member_task_ids)

    # Tier 2: same_drawing_no (exclude Tier-1 duplicates so each Tier-1 cluster participates via its canonical)
    by_dno: Dict[str, List[TaskRecord]] = {}
    for t in tasks:
        if t.task_id in assigned_duplicate_ids:
            continue
        dno_key = _extract_valid_drawing_no_key(t)
        if dno_key:
            by_dno.setdefault(dno_key, []).append(t)

    for dno_key, members in by_dno.items():
        if len(members) < 2:
            continue
        group_counter += 1
        grp = _make_group(group_counter, "same_drawing_no", dno_key, members)
        groups.append(grp)
        assigned_duplicate_ids.update(grp.duplicate_task_ids)
        all_involved_ids.update(grp.member_task_ids)

    # Tier 3: same_filename (only tasks not yet in any duplicate group, across >=2 distinct canonical paths)
    by_stem: Dict[str, List[TaskRecord]] = {}
    for t in tasks:
        if t.task_id in all_involved_ids:
            continue
        stem = _extract_valid_filename_stem(t)
        if stem:
            by_stem.setdefault(stem, []).append(t)

    for stem_key, members in by_stem.items():
        if len(members) < 2:
            continue
        distinct_paths: Set[str] = set()
        for m in members:
            raw_p = (m.source_path or m.image_path or "").strip()
            if not raw_p:
                continue
            canon_p = canonicalize_path(raw_p)
            if canon_p:
                distinct_paths.add(os.path.normcase(canon_p))
        if len(distinct_paths) < 2:
            continue
        group_counter += 1
        grp = _make_group(group_counter, "same_filename", stem_key, members)
        groups.append(grp)
        assigned_duplicate_ids.update(grp.duplicate_task_ids)
        all_involved_ids.update(grp.member_task_ids)

    return DuplicateReport(
        groups=groups,
        duplicate_task_ids=assigned_duplicate_ids,
        all_involved_task_ids=all_involved_ids,
    )


def order_groups_for_propagation(groups: Sequence[DuplicateGroup]) -> List[DuplicateGroup]:
    """Order duplicate groups topologically (root masters before downstream groups) for spec propagation."""
    remaining: List[DuplicateGroup] = list(groups)
    ordered: List[DuplicateGroup] = []
    while remaining:
        dup_sets = [set(g.duplicate_task_ids) for g in remaining]
        ready_indices: List[int] = []
        for idx, grp in enumerate(remaining):
            is_downstream = any(
                grp.canonical_task_id in dup_sets[other_idx]
                for other_idx in range(len(remaining))
                if other_idx != idx
            )
            if not is_downstream:
                ready_indices.append(idx)
        if not ready_indices:
            # Break any user-introduced cycle deterministically.
            ordered.append(remaining.pop(0))
            continue
        ready_set = set(ready_indices)
        for idx in ready_indices:
            ordered.append(remaining[idx])
        remaining = [g for i, g in enumerate(remaining) if i not in ready_set]
    return ordered


def reuse_canonical_spec_on_duplicate(master: TaskRecord, dup: TaskRecord) -> bool:
    """Copy a valid non-UNREADABLE canonical spec onto a duplicate task without mutating identity fields."""
    if master is dup or master.task_id == dup.task_id:
        return False
    spec = master.get_spec()
    if spec is None:
        return False
    if (spec.drawing_number or "").strip().upper().startswith("UNREADABLE"):
        return False

    dup.spec_json = master.spec_json
    dup.custom_script = master.custom_script
    if not (dup.drawing_number or "").strip() and (master.drawing_number or "").strip():
        dup.drawing_number = master.drawing_number
    if not (dup.part_name or "").strip() and (master.part_name or "").strip():
        dup.part_name = master.part_name
    if not (dup.material or "").strip() and (master.material or "").strip():
        dup.material = master.material
    dup.calculated_mass_kg = master.calculated_mass_kg
    dup.mass_diff_pct = master.mass_diff_pct

    dup.analyze_status = "完成(复用主本)"
    if dup.md5_state == "modified":
        dup.md5_state = "exact" if (dup.file_md5 or "").strip() else ""

    dup.tags = normalize_task_tags([*dup.tags, DUPLICATE_TAG])

    master_path = (master.source_path or master.image_path or "").strip()
    master_file = Path(master_path).name if master_path else ""
    master_dno = (master.drawing_number or "").strip()
    if master_dno and master_file:
        ref_label = f"{master_dno} ({master_file})"
    elif master_dno:
        ref_label = master_dno
    elif master_file:
        ref_label = master_file
    else:
        ref_label = master.task_id

    sw_ready = master.sw_status == "完成" and _has_completed_sw_artifacts(master)
    sw_note = "；主本已有完成的 3D/工程图输出文件，可直接复用" if sw_ready else ""
    dup.notes = f"已复用主本 {ref_label} 的识别规格{sw_note}"
    return True


# ======================================================================
# Reversible Duplicate Quarantine & Disk-Model Deduplication (Headless)
# ======================================================================

@dataclass
class QuarantineFileEntry:
    """One file moved into a reversible quarantine batch."""

    category: QuarantineCategory
    original_path: str
    quarantined_path: str
    file_size: int
    file_md5: str
    task_id: str = ""
    drawing_number: str = ""
    group_id: str = ""
    master_drawing_number: str = ""
    master_path: str = ""


@dataclass
class QuarantineReport:
    """Outcome of a duplicate quarantine batch operation."""

    batch_dir: str = ""
    manifest_path: str = ""
    moved_entries: List[QuarantineFileEntry] = field(default_factory=list)
    skipped_shared: List[str] = field(default_factory=list)
    skipped_locked: List[Tuple[str, str]] = field(default_factory=list)
    skipped_missing: List[str] = field(default_factory=list)
    removed_task_ids: List[str] = field(default_factory=list)
    removed_empty_dirs: List[str] = field(default_factory=list)

    def summary_line(self) -> str:
        is_trash = (not self.manifest_path) or (Path(self.manifest_path).name == TRASH_MANIFEST_NAME)
        target_lbl = "回收站" if is_trash else "隔离区"
        src_cnt = sum(1 for e in self.moved_entries if e.category == "source_drawing")
        mdl_cnt = sum(1 for e in self.moved_entries if e.category == "model_3d_or_drawing")
        parts: List[str] = []
        if self.moved_entries:
            detail_bits: List[str] = []
            if src_cnt:
                detail_bits.append(f"原始图纸 {src_cnt} 个")
            if mdl_cnt:
                detail_bits.append(f"3D/工程图 {mdl_cnt} 个")
            detail = f"（{'，'.join(detail_bits)}）" if detail_bits else ""
            parts.append(f"已移入{target_lbl} {len(self.moved_entries)} 个文件{detail}")
        else:
            parts.append(f"未移动任何文件到{target_lbl}")
        if self.removed_empty_dirs:
            parts.append(f"清理空目录 {len(self.removed_empty_dirs)} 个")
        if self.skipped_shared:
            parts.append(f"保护主本/共享文件 {len(self.skipped_shared)} 个")
        if self.skipped_locked:
            parts.append(f"占用或安全跳过 {len(self.skipped_locked)} 个")
        if self.skipped_missing:
            parts.append(f"原路径缺失 {len(self.skipped_missing)} 个")
        return "；".join(parts)


@dataclass
class RestoreQuarantineReport:
    """Outcome of restoring a quarantine batch back to original paths."""

    batch_dir: str = ""
    restored_count: int = 0
    skipped_conflict: List[Tuple[str, str]] = field(default_factory=list)
    skipped_missing: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)

    def summary_line(self) -> str:
        parts: List[str] = [f"已还原 {self.restored_count} 个文件"]
        if self.skipped_conflict:
            parts.append(f"目标已存在跳过 {len(self.skipped_conflict)} 个")
        if self.skipped_missing:
            parts.append(f"隔离文件缺失 {len(self.skipped_missing)} 个")
        if self.failed:
            parts.append(f"失败/拒绝 {len(self.failed)} 个")
        return "；".join(parts)


@dataclass
class DiskModelFile:
    """One 3D model or engineering drawing file discovered on disk."""

    path: str
    rel_display: str
    drawing_no: str
    ext: str
    size: int
    mtime_ns: int
    file_md5: str
    is_referenced_by_task: bool


@dataclass
class DiskModelDuplicateGroup:
    """One cluster of duplicate 3D model or engineering drawing files on disk."""

    group_id: str
    match_tier: DiskMatchTier
    match_label: str
    match_key: str
    ext: str
    canonical_path: str
    member_files: List[DiskModelFile]
    duplicate_paths: List[str]


@dataclass
class DiskModelDuplicateReport:
    """Aggregated 2-tier duplicate report for on-disk 3D models & engineering drawings."""

    groups: List[DiskModelDuplicateGroup] = field(default_factory=list)
    duplicate_paths: Set[str] = field(default_factory=set)
    all_involved_paths: Set[str] = field(default_factory=set)

    @property
    def exact_group_count(self) -> int:
        return sum(1 for g in self.groups if g.match_tier == "exact_md5")

    @property
    def drawing_no_group_count(self) -> int:
        return sum(1 for g in self.groups if g.match_tier == "same_drawing_no")

    def summary_line(self) -> str:
        if not self.groups:
            return "未发现已建重复 3D 模型或工程图"
        bits: List[str] = []
        if self.exact_group_count:
            bits.append(f"完全相同模型/图纸 {self.exact_group_count} 组")
        if self.drawing_no_group_count:
            bits.append(f"相同图号模型/图纸 {self.drawing_no_group_count} 组")
        detail = f"（{'、'.join(bits)}）" if bits else ""
        return (
            f"发现 {len(self.groups)} 组已建重复 3D 模型/工程图{detail}，"
            f"含 {len(self.duplicate_paths)} 个重复文件"
        )


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _norm_path_key(path: Path | str) -> str:
    canon = canonicalize_path(path)
    if canon:
        return os.path.normcase(canon)
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(os.path.abspath(raw))
    except (OSError, ValueError):
        return ""


def _abs_norm_key(path: Path | str) -> str:
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        return ""
    try:
        return os.path.normcase(os.path.abspath(raw))
    except (OSError, ValueError):
        return ""


def _is_link_or_reparse_point(path: Path | str) -> bool:
    """Return True if `path` is a symlink, Windows junction/reparse point, or fails lstat unexpectedly."""
    try:
        if os.path.islink(path):
            return True
    except OSError:
        return True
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


def _has_symlink_component_under(base_dir: Path, target: Path) -> bool:
    """Check every lexical segment from `target` upward to `base_dir` for symlinks/junctions."""
    try:
        base_res = base_dir.resolve()
    except (OSError, ValueError):
        return True
    cur = target
    while True:
        if _is_link_or_reparse_point(cur):
            return True
        try:
            if cur.resolve() == base_res:
                return False
        except (OSError, ValueError):
            return True
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent


def _has_reparse_ancestor(path: Path) -> bool:
    """Return True if any non-root ancestor directory of `path` is a symlink or reparse point."""
    for anc in path.parents:
        if anc == anc.parent:
            break
        if _is_link_or_reparse_point(anc):
            return True
    return False


def _is_path_inside(child: Path | str, ancestor: Path | str) -> bool:
    c_key = _norm_path_key(child)
    a_key = _norm_path_key(ancestor)
    if not c_key or not a_key:
        return False
    try:
        return os.path.commonpath([c_key, a_key]) == a_key
    except ValueError:
        return False


def _compute_file_md5(path: Path) -> Tuple[str, int, int]:
    """Stream 1 MiB chunks to compute lowercase MD5, returning (md5_hex, size, mtime_ns)."""
    hasher = hashlib.md5()
    with open(path, "rb") as fh:
        st = os.fstat(fh.fileno())
        while True:
            chunk = fh.read(_MD5_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower(), int(st.st_size), int(st.st_mtime_ns)


def _sanitize_path_segment(raw: str, fallback: str = "group", max_len: int = 64) -> str:
    text = _DRIVE_PREFIX_RE.sub("", str(raw or "").strip())
    text = text.replace("\\", "_").replace("/", "_")
    while ".." in text:
        text = text.replace("..", "_")
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("_", text)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._") or fallback
    return cleaned


def _sanitize_filename(name: str, fallback: str = "file") -> str:
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    raw = _DRIVE_PREFIX_RE.sub("", raw)
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("_", raw).strip().strip(".")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    stem, ext = os.path.splitext(cleaned)
    stem = stem.strip().rstrip(". ")
    if not stem or stem in (".", ".."):
        stem = fallback
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    ext = _UNSAFE_PATH_CHARS_RE.sub("", ext)
    max_stem_len = max(16, 120 - len(ext))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(". ") or fallback
    return f"{stem}{ext}"


def _allocate_unique_dest(dest_dir: Path, filename: str) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    base_resolved = dest_dir.resolve()
    safe_name = _sanitize_filename(filename, fallback="file")
    stem, ext = os.path.splitext(safe_name)
    cand = base_resolved / safe_name
    if not cand.exists() and not _is_link_or_reparse_point(cand):
        return cand
    for idx in range(2, 1000):
        numbered = base_resolved / f"{stem}_{idx}{ext}"
        if not numbered.exists() and not _is_link_or_reparse_point(numbered):
            return numbered
    return base_resolved / f"{stem}_{uuid.uuid4().hex[:8]}{ext}"


def _safe_move_file(src: Path, dst: Path) -> None:
    """Safely move a regular file, falling back to verified copy+replace+unlink on cross-device moves."""
    if _is_link_or_reparse_point(src):
        raise OSError(f"拒绝移动符号链接或联接点：{src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        is_cross_dev = exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17
        if not is_cross_dev:
            raise

    src_md5, src_size, _ = _compute_file_md5(src)
    tmp_dst = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(src, "rb") as rfh, open(tmp_dst, "wb") as wfh:
            shutil.copyfileobj(rfh, wfh, length=_MD5_CHUNK_SIZE)
            wfh.flush()
            os.fsync(wfh.fileno())
        tmp_md5, tmp_size, _ = _compute_file_md5(tmp_dst)
        if tmp_size != src_size or tmp_md5 != src_md5:
            raise OSError(
                f"跨盘复制校验不一致 ({src.name}: size {tmp_size}!={src_size}, md5 {tmp_md5}!={src_md5})"
            )
        os.replace(tmp_dst, dst)
    except Exception:
        try:
            if tmp_dst.exists():
                tmp_dst.unlink()
        except OSError:
            pass
        raise

    try:
        src.unlink()
    except OSError:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        raise


def _prune_empty_dirs(root_dir: Path, *, remove_root_if_empty: bool = False) -> None:
    """Remove empty subdirectories bottom-up under `root_dir` without following symlinks."""
    if not root_dir.is_dir() or _is_link_or_reparse_point(root_dir):
        return
    for cur_dir, _dirnames, _filenames in os.walk(root_dir, topdown=False, followlinks=False):
        cur_path = Path(cur_dir)
        if cur_path == root_dir and not remove_root_if_empty:
            continue
        if _is_link_or_reparse_point(cur_path):
            continue
        try:
            if not any(cur_path.iterdir()):
                cur_path.rmdir()
        except OSError:
            continue


def _is_trash_root_path(path: Path) -> bool:
    return path.name.lower() in (PACKAGE_TRASH_DIR_NAME.lower(), FOLDER_TRASH_DIR_NAME.lower())


def _is_legacy_quarantine_root_path(path: Path) -> bool:
    return path.name.lower() in (PACKAGE_QUARANTINE_DIR_NAME.lower(), FOLDER_QUARANTINE_DIR_NAME.lower())


def _manifest_name_for_root(q_root: Path) -> str:
    return TRASH_MANIFEST_NAME if _is_trash_root_path(q_root) else QUARANTINE_MANIFEST_NAME


def _find_batch_manifest(batch_dir: Path) -> Optional[Path]:
    for name in (TRASH_MANIFEST_NAME, QUARANTINE_MANIFEST_NAME):
        cand = batch_dir / name
        if _is_link_or_reparse_point(cand):
            return None
        if cand.is_file():
            return cand
    return None


def _is_filesystem_root(path: Path) -> bool:
    return path == path.parent


def _prune_moved_file_parents(
    moved_orig_paths: Sequence[str],
    *,
    quarantine_root: Path,
    active_package_root: Optional[Path | str] = None,
    stop_roots: Sequence[Path | str] = (),
) -> List[str]:
    """Walk upward from each moved file's parent and remove emptied subdirectories safely."""
    removed: List[str] = []
    removed_norms: Set[str] = set()
    q_norm = _norm_path_key(quarantine_root)

    pkg_root: Optional[Path] = None
    pkg_boundaries: List[Path] = []
    protected_norms: Set[str] = set()
    if active_package_root is not None and str(active_package_root).strip():
        pkg_root = Path(str(active_package_root).strip()).resolve()
        protected_norms.add(_norm_path_key(pkg_root))
        for sub_name in _PACKAGE_PRUNE_BOUNDARY_SUBDIRS:
            sub_p = (pkg_root / sub_name).resolve()
            pkg_boundaries.append(sub_p)
            protected_norms.add(_norm_path_key(sub_p))
        for top_low in _PACKAGE_PROTECTED_TOP_SUBDIRS:
            protected_norms.add(_norm_path_key(pkg_root / top_low))

    extra_stop_norms: Set[str] = set()
    if q_norm:
        extra_stop_norms.add(q_norm)
    q_parent = quarantine_root.parent
    if q_parent != quarantine_root and not _is_filesystem_root(q_parent):
        extra_stop_norms.add(_norm_path_key(q_parent))
    for sr in stop_roots:
        if sr and str(sr).strip():
            sr_p = Path(str(sr).strip()).resolve()
            extra_stop_norms.add(_norm_path_key(sr_p))

    def _allowed_to_prune(cur: Path) -> bool:
        if _is_filesystem_root(cur):
            return False
        cur_norm = _norm_path_key(cur)
        if not cur_norm or cur_norm in protected_norms or cur_norm in extra_stop_norms:
            return False
        if q_norm and _is_path_inside(cur, quarantine_root):
            return False
        if pkg_root is not None:
            in_boundary = False
            for b in pkg_boundaries:
                if _is_path_inside(cur, b) and cur_norm != _norm_path_key(b):
                    in_boundary = True
                    break
            if not in_boundary:
                return False
            if cur.name.lower() in _PACKAGE_PROTECTED_TOP_SUBDIRS:
                return False
            return True
        # Standalone folder mode: strictly bound inside explicit stop_roots (or q_root.parent if omitted).
        allowed_bases: List[Path] = []
        if stop_roots:
            for sr in stop_roots:
                if sr and str(sr).strip():
                    try:
                        allowed_bases.append(Path(str(sr).strip()).resolve())
                    except (OSError, ValueError):
                        continue
        elif q_parent != quarantine_root and not _is_filesystem_root(q_parent):
            allowed_bases.append(q_parent)
        for ab in allowed_bases:
            ab_norm = _norm_path_key(ab)
            if ab_norm and _is_path_inside(cur, ab) and cur_norm != ab_norm:
                return True
        return False

    unique_parents: List[Path] = []
    seen_parents: Set[str] = set()
    for raw in moved_orig_paths:
        if not raw:
            continue
        try:
            p = Path(raw).resolve().parent
        except (OSError, ValueError):
            continue
        pk = _norm_path_key(p)
        if pk and pk not in seen_parents:
            seen_parents.add(pk)
            unique_parents.append(p)
    unique_parents.sort(key=lambda p: len(p.parts), reverse=True)

    for start_dir in unique_parents:
        cur = start_dir
        while _allowed_to_prune(cur):
            cur_norm = _norm_path_key(cur)
            if cur_norm in removed_norms:
                cur = cur.parent
                continue
            if _is_link_or_reparse_point(cur) or _has_reparse_ancestor(cur):
                break
            if not cur.is_dir():
                cur = cur.parent
                continue
            try:
                if any(cur.iterdir()):
                    break
                cur.rmdir()
                removed.append(str(cur))
                removed_norms.add(cur_norm)
            except OSError:
                break
            cur = cur.parent
    return removed


def _new_batch_dir_path(quarantine_root: Path) -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return quarantine_root / f"batch_{stamp}_{uuid.uuid4().hex[:6]}"


def _write_quarantine_manifest(
    batch_dir: Path,
    quarantine_root: Path,
    entries: Sequence[QuarantineFileEntry],
    *,
    active_package_root: Optional[Path | str] = None,
    reason: str = "dedup",
    removed_empty_dirs: Optional[Sequence[str]] = None,
    task_snapshots: Optional[Sequence[Dict[str, Any]]] = None,
) -> Path:
    q_resolved = quarantine_root.resolve()
    manifest_name = _manifest_name_for_root(q_resolved)
    manifest_path = batch_dir / manifest_name
    payload: Dict[str, Any] = {
        "schema_version": QUARANTINE_MANIFEST_SCHEMA_VERSION,
        "created_at": _now_iso(),
        "quarantine_root": str(q_resolved),
        "batch_name": batch_dir.name,
        "reason": str(reason or "dedup"),
        "active_package_root": str(Path(active_package_root).resolve())
        if active_package_root and str(active_package_root).strip()
        else "",
        "removed_empty_dirs": [str(p) for p in (removed_empty_dirs or ()) if str(p).strip()],
        "entries": [asdict(e) for e in entries],
    }
    if task_snapshots is not None:
        payload["task_snapshots"] = list(task_snapshots)
    atomic_write_text(
        manifest_path,
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return manifest_path


def resolve_quarantine_root(
    *,
    active_package_root: Optional[Path | str] = None,
    output_dir: Path | str = "",
) -> Path:
    """Resolve the legacy quarantine root folder for either package mode or standalone folder mode."""
    if active_package_root is not None and str(active_package_root).strip():
        return Path(str(active_package_root).strip()).resolve() / PACKAGE_QUARANTINE_DIR_NAME
    if output_dir is not None and str(output_dir).strip():
        return Path(str(output_dir).strip()).resolve() / FOLDER_QUARANTINE_DIR_NAME
    return (Path.cwd() / FOLDER_QUARANTINE_DIR_NAME).resolve()


def resolve_trash_root(
    *,
    active_package_root: Optional[Path | str] = None,
    output_dir: Path | str = "",
) -> Path:
    """Resolve the dedicated Trash root folder for either package mode or standalone folder mode."""
    if active_package_root is not None and str(active_package_root).strip():
        return Path(str(active_package_root).strip()).resolve() / PACKAGE_TRASH_DIR_NAME
    if output_dir is not None and str(output_dir).strip():
        return Path(str(output_dir).strip()).resolve() / FOLDER_TRASH_DIR_NAME
    return (Path.cwd() / FOLDER_TRASH_DIR_NAME).resolve()


def quarantine_duplicate_tasks(
    groups: Sequence[DuplicateGroup],
    all_tasks: Sequence[TaskRecord],
    quarantine_root: Path | str,
    *,
    isolate_sources: bool = True,
    isolate_models: bool = True,
    active_package_root: Optional[Path | str] = None,
    prune_empty_source_dirs: bool = True,
    stop_roots: Sequence[Path | str] = (),
) -> QuarantineReport:
    """Safely isolate duplicate task source drawings and/or 3D/drawing outputs into a reversible batch."""
    report = QuarantineReport()
    if not groups or (not isolate_sources and not isolate_models):
        return report

    q_root = Path(quarantine_root).resolve()
    task_by_id: Dict[str, TaskRecord] = {t.task_id: t for t in all_tasks}

    # Ironclad master protection: no task that is canonical in ANY group may be treated as a duplicate.
    canonical_ids: Set[str] = {g.canonical_task_id for g in groups if g.canonical_task_id}
    dup_to_group: Dict[str, DuplicateGroup] = {}
    duplicate_task_ids: List[str] = []
    seen_dup_ids: Set[str] = set()
    for grp in groups:
        for did in grp.duplicate_task_ids:
            if not did or did in canonical_ids or did in seen_dup_ids:
                continue
            if did in task_by_id:
                seen_dup_ids.add(did)
                duplicate_task_ids.append(did)
                dup_to_group[did] = grp

    if not duplicate_task_ids:
        return report

    # Collect ALL path fields from every preserved/non-duplicate task (including every canonical master).
    protected_paths: Set[str] = set()
    for t in all_tasks:
        if t.task_id in seen_dup_ids:
            continue
        for attr in _ALL_TASK_PATH_ATTRS:
            raw = (getattr(t, attr, "") or "").strip()
            if not raw:
                continue
            norm_k = _norm_path_key(raw)
            if norm_k:
                protected_paths.add(norm_k)
            abs_k = _abs_norm_key(raw)
            if abs_k:
                protected_paths.add(abs_k)

    batch_dir = _new_batch_dir_path(q_root)
    already_moved_norms: Dict[str, QuarantineFileEntry] = {}
    recorded_shared: Set[str] = set()
    recorded_missing: Set[str] = set()

    def _try_move_one(
        raw_path: str,
        *,
        category: QuarantineCategory,
        subdir_name: str,
        hint: str,
        dup: TaskRecord,
        grp: DuplicateGroup,
        master_dno: str,
        master_path: str,
    ) -> Tuple[bool, bool, bool]:
        """Attempt to isolate one file; return (moved_or_already_moved, had_lock_error, skipped_as_shared)."""
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return False, False, False

        if _is_link_or_reparse_point(cleaned):
            report.skipped_locked.append((cleaned, "跳过符号链接或联接点（安全保护）"))
            return False, True, False

        norm_k = _norm_path_key(cleaned)
        abs_k = _abs_norm_key(cleaned)

        if norm_k and norm_k in already_moved_norms:
            return True, False, False

        if (norm_k and norm_k in protected_paths) or (abs_k and abs_k in protected_paths):
            key = norm_k or abs_k or cleaned
            if key not in recorded_shared:
                recorded_shared.add(key)
                report.skipped_shared.append(cleaned)
            return False, False, True

        src_path = Path(cleaned)
        try:
            exists = src_path.exists()
        except OSError as exc:
            report.skipped_locked.append((cleaned, str(exc)))
            return False, True, False

        if not exists:
            key = norm_k or abs_k or cleaned
            if key not in recorded_missing:
                recorded_missing.add(key)
                report.skipped_missing.append(cleaned)
            return False, False, False

        if not src_path.is_file():
            return False, False, False

        if _is_path_inside(src_path, q_root):
            return False, False, False

        try:
            resolved_src = src_path.resolve()
            file_md5, file_size, _mtime_ns = _compute_file_md5(resolved_src)
            dst_dir = batch_dir / subdir_name / _sanitize_path_segment(hint, fallback="group")
            dst_path = _allocate_unique_dest(dst_dir, resolved_src.name)
            _safe_move_file(resolved_src, dst_path)
        except (PermissionError, OSError) as exc:
            report.skipped_locked.append((cleaned, str(exc)))
            return False, True, False

        entry = QuarantineFileEntry(
            category=category,
            original_path=str(resolved_src),
            quarantined_path=str(dst_path.resolve()),
            file_size=file_size,
            file_md5=file_md5,
            task_id=dup.task_id,
            drawing_number=(dup.drawing_number or "").strip(),
            group_id=grp.group_id,
            master_drawing_number=master_dno,
            master_path=master_path,
        )
        report.moved_entries.append(entry)
        if norm_k:
            already_moved_norms[norm_k] = entry
        if abs_k:
            already_moved_norms[abs_k] = entry
        return True, False, False

    for did in duplicate_task_ids:
        dup = task_by_id[did]
        grp = dup_to_group[did]
        master = task_by_id.get(grp.canonical_task_id)
        master_dno = (master.drawing_number or "").strip() if master is not None else ""
        master_path = ((master.source_path or master.image_path or "").strip()) if master is not None else ""
        dup_had_lock_error = False
        dup_moved_any = False
        dup_source_shared = False

        if isolate_sources:
            src_raw = (dup.source_path or "").strip()
            used_image_as_source = False
            if not src_raw and (dup.source_kind or "").strip().lower() == "image":
                src_raw = (dup.image_path or "").strip()
                used_image_as_source = True
            if src_raw:
                src_hint = dup.effective_group() or Path(src_raw).parent.name or grp.group_id
                src_norm = _norm_path_key(src_raw)
                src_abs = _abs_norm_key(src_raw)
                img_raw = (dup.image_path or "").strip()
                dxf_raw = (dup.dxf_path or "").strip()
                img_matches_src = used_image_as_source or (
                    bool(img_raw)
                    and (
                        (bool(src_norm) and _norm_path_key(img_raw) == src_norm)
                        or (bool(src_abs) and _abs_norm_key(img_raw) == src_abs)
                    )
                )
                dxf_matches_src = bool(dxf_raw) and (
                    (bool(src_norm) and _norm_path_key(dxf_raw) == src_norm)
                    or (bool(src_abs) and _abs_norm_key(dxf_raw) == src_abs)
                )
                moved, locked, shared = _try_move_one(
                    src_raw,
                    category="source_drawing",
                    subdir_name=_QUARANTINE_SOURCES_SUBDIR,
                    hint=src_hint,
                    dup=dup,
                    grp=grp,
                    master_dno=master_dno,
                    master_path=master_path,
                )
                if locked:
                    dup_had_lock_error = True
                if shared:
                    dup_source_shared = True
                if moved:
                    dup_moved_any = True
                    if not used_image_as_source:
                        dup.source_path = ""
                    if img_matches_src:
                        dup.image_path = ""
                    if dxf_matches_src:
                        dup.dxf_path = ""

        if isolate_models:
            for attr in _MODEL_ARTIFACT_ATTRS:
                val = (getattr(dup, attr, "") or "").strip()
                if not val:
                    continue
                mdl_hint = dup.effective_group() or Path(val).parent.name or grp.group_id
                moved, locked, _shared = _try_move_one(
                    val,
                    category="model_3d_or_drawing",
                    subdir_name=_QUARANTINE_MODELS_SUBDIR,
                    hint=mdl_hint,
                    dup=dup,
                    grp=grp,
                    master_dno=master_dno,
                    master_path=master_path,
                )
                if locked:
                    dup_had_lock_error = True
                if moved:
                    dup_moved_any = True
                    setattr(dup, attr, "")

        if not dup_had_lock_error and (dup_moved_any or (isolate_sources and dup_source_shared)):
            report.removed_task_ids.append(did)

    if report.moved_entries:
        if prune_empty_source_dirs and not _is_legacy_quarantine_root_path(q_root):
            report.removed_empty_dirs = _prune_moved_file_parents(
                [e.original_path for e in report.moved_entries],
                quarantine_root=q_root,
                active_package_root=active_package_root,
                stop_roots=stop_roots,
            )
        manifest_path = _write_quarantine_manifest(
            batch_dir,
            q_root,
            report.moved_entries,
            active_package_root=active_package_root,
            reason="dedup_duplicate_tasks",
            removed_empty_dirs=report.removed_empty_dirs,
        )
        report.batch_dir = str(batch_dir.resolve())
        report.manifest_path = str(manifest_path.resolve())
    else:
        _prune_empty_dirs(batch_dir, remove_root_if_empty=True)
        report.batch_dir = ""
        report.manifest_path = ""

    return report


def _extract_disk_model_drawing_no(filepath: str) -> str:
    guessed = guess_drawing_no_from_filename(filepath)
    if not guessed or is_placeholder_drawing_no(guessed):
        return ""
    up = guessed.upper()
    if up.startswith("UNREADABLE") or up in _IGNORED_DRAWING_NO_TOKENS:
        return ""
    if guessed.lower() in _GENERIC_FILENAME_STEMS:
        return ""
    norm = normalize_drawing_no(guessed)
    if len(norm) < 2 or is_placeholder_drawing_no(norm):
        return ""
    if norm.startswith("UNREADABLE") or norm in _IGNORED_DRAWING_NO_TOKENS:
        return ""
    if norm.lower() in _GENERIC_FILENAME_STEMS:
        return ""
    return norm


@dataclass
class _ScannedDiskCandidate:
    file: DiskModelFile
    norm_key: str
    rel_depth: int
    in_temp_subfolder: bool


def _has_temp_subfolder_segment(rel_parent_parts: Tuple[str, ...]) -> bool:
    for seg in rel_parent_parts:
        low = seg.lower()
        if any(tok in low for tok in _TEMP_SUBFOLDER_TOKENS):
            return True
    return False


def _disk_canonical_sort_key(cand: _ScannedDiskCandidate) -> Tuple[int, int, int, int, int, str]:
    return (
        0 if cand.file.is_referenced_by_task else 1,
        1 if cand.in_temp_subfolder else 0,
        cand.rel_depth,
        -cand.file.mtime_ns,
        -cand.file.size,
        cand.norm_key,
    )


def find_duplicate_disk_models(
    search_dirs: Sequence[Path | str],
    *,
    all_tasks: Sequence[TaskRecord] = (),
    quarantine_root: Optional[Path | str] = None,
) -> DiskModelDuplicateReport:
    """Scan output directories for duplicate 3D models & engineering drawings across 2 tiers."""
    q_root_norm = _norm_path_key(quarantine_root) if quarantine_root and str(quarantine_root).strip() else ""

    # Identify model paths referenced by active/non-duplicate tasks AND all task source blueprint inputs.
    dup_task_ids: Set[str] = (
        find_duplicate_tasks(all_tasks).duplicate_task_ids if len(all_tasks) >= 2 else set()
    )
    active_task_model_norms: Set[str] = set()
    task_source_norms: Set[str] = set()
    for t in all_tasks:
        for src_attr in _TASK_SOURCE_INPUT_ATTRS:
            raw_src = (getattr(t, src_attr, "") or "").strip()
            if not raw_src:
                continue
            nk = _norm_path_key(raw_src)
            if nk:
                task_source_norms.add(nk)
            ak = _abs_norm_key(raw_src)
            if ak:
                task_source_norms.add(ak)
        if t.task_id in dup_task_ids:
            continue
        for attr in _TASK_MODEL_REF_ATTRS:
            raw = (getattr(t, attr, "") or "").strip()
            if not raw:
                continue
            nk = _norm_path_key(raw)
            if nk:
                active_task_model_norms.add(nk)

    by_norm: Dict[str, _ScannedDiskCandidate] = {}

    for raw_dir in search_dirs:
        if not raw_dir or not str(raw_dir).strip():
            continue
        root_p = Path(str(raw_dir).strip())
        if not root_p.is_dir() or _is_link_or_reparse_point(root_p):
            continue
        root_resolved = root_p.resolve()
        if q_root_norm and _is_path_inside(root_resolved, q_root_norm):
            continue

        stack: List[Path] = [root_resolved]
        while stack:
            cur_dir = stack.pop()
            try:
                with os.scandir(cur_dir) as entries:
                    entry_list = list(entries)
            except OSError:
                continue

            for entry in entry_list:
                name = entry.name
                if not name:
                    continue
                entry_path = Path(entry.path)
                if _is_link_or_reparse_point(entry_path):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    low_name = name.lower()
                    if name.startswith(".") or low_name in _DISK_SCAN_SKIP_DIRS:
                        continue
                    if q_root_norm and _is_path_inside(entry_path, q_root_norm):
                        continue
                    stack.append(entry_path)
                    continue

                if name.startswith("~$") or name.startswith("._"):
                    continue
                ext = Path(name).suffix.lower()
                if ext not in _DISK_MODEL_EXT_SET:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue

                canon_str = canonicalize_path(entry_path)
                if not canon_str:
                    continue
                norm_k = os.path.normcase(canon_str)
                abs_k = _abs_norm_key(entry_path)
                if norm_k in task_source_norms or (abs_k and abs_k in task_source_norms):
                    continue
                try:
                    rel_path = Path(canon_str).relative_to(root_resolved)
                    rel_display = rel_path.as_posix()
                    rel_parent_parts = rel_path.parent.parts
                    rel_depth = len(rel_parent_parts)
                except ValueError:
                    rel_display = Path(canon_str).name
                    rel_parent_parts = ()
                    rel_depth = 0

                in_temp = _has_temp_subfolder_segment(rel_parent_parts)
                cand = _ScannedDiskCandidate(
                    file=DiskModelFile(
                        path=canon_str,
                        rel_display=rel_display,
                        drawing_no=_extract_disk_model_drawing_no(canon_str),
                        ext=ext,
                        size=int(st.st_size),
                        mtime_ns=int(st.st_mtime_ns),
                        file_md5="",
                        is_referenced_by_task=(norm_k in active_task_model_norms),
                    ),
                    norm_key=norm_k,
                    rel_depth=rel_depth,
                    in_temp_subfolder=in_temp,
                )
                prev = by_norm.get(norm_k)
                if prev is None or (cand.rel_depth, int(cand.in_temp_subfolder)) < (
                    prev.rel_depth,
                    int(prev.in_temp_subfolder),
                ):
                    by_norm[norm_k] = cand

    candidates = list(by_norm.values())
    if len(candidates) < 2:
        return DiskModelDuplicateReport()

    # Fast size+ext pre-grouping so MD5 is only computed for same-(ext, size) collisions.
    by_ext_size: Dict[Tuple[str, int], List[_ScannedDiskCandidate]] = {}
    for cand in candidates:
        by_ext_size.setdefault((cand.file.ext, cand.file.size), []).append(cand)

    for bucket in by_ext_size.values():
        if len(bucket) < 2:
            continue
        for cand in bucket:
            try:
                md5_hex, _sz, _mt = _compute_file_md5(Path(cand.file.path))
                cand.file.file_md5 = md5_hex
            except OSError as exc:
                logger.debug("跳过无法读取计算 MD5 的磁盘模型 %s: %s", cand.file.path, exc)

    groups: List[DiskModelDuplicateGroup] = []
    tier1_dup_norms: Set[str] = set()
    all_dup_paths: Set[str] = set()
    all_involved_paths: Set[str] = set()
    group_counter = 0

    # Tier 1: exact_md5
    by_ext_md5: Dict[Tuple[str, str], List[_ScannedDiskCandidate]] = {}
    for cand in candidates:
        if cand.file.file_md5:
            by_ext_md5.setdefault((cand.file.ext, cand.file.file_md5), []).append(cand)

    for (ext, md5_hex), members in sorted(by_ext_md5.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_disk_canonical_sort_key)
        canonical = ordered[0]
        dups = ordered[1:]
        group_counter += 1
        dup_paths = [c.file.path for c in dups]
        grp = DiskModelDuplicateGroup(
            group_id=f"disk_md5_{group_counter:03d}",
            match_tier="exact_md5",
            match_label="完全相同模型/图纸 (MD5)",
            match_key=md5_hex,
            ext=ext,
            canonical_path=canonical.file.path,
            member_files=[c.file for c in ordered],
            duplicate_paths=dup_paths,
        )
        groups.append(grp)
        for c in dups:
            tier1_dup_norms.add(c.norm_key)
        all_dup_paths.update(dup_paths)
        all_involved_paths.update(c.file.path for c in ordered)

    # Tier 2: same_drawing_no (remaining non-duplicate candidates so Tier-1 duplicates aren't double-counted)
    by_ext_dno: Dict[Tuple[str, str], List[_ScannedDiskCandidate]] = {}
    for cand in candidates:
        if cand.norm_key in tier1_dup_norms:
            continue
        if cand.file.drawing_no:
            by_ext_dno.setdefault((cand.file.ext, cand.file.drawing_no), []).append(cand)

    for (ext, dno_key), members in sorted(by_ext_dno.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_disk_canonical_sort_key)
        canonical = ordered[0]
        dups = ordered[1:]
        group_counter += 1
        dup_paths = [c.file.path for c in dups]
        grp = DiskModelDuplicateGroup(
            group_id=f"disk_dno_{group_counter:03d}",
            match_tier="same_drawing_no",
            match_label="相同图号模型/图纸",
            match_key=dno_key,
            ext=ext,
            canonical_path=canonical.file.path,
            member_files=[c.file for c in ordered],
            duplicate_paths=dup_paths,
        )
        groups.append(grp)
        all_dup_paths.update(dup_paths)
        all_involved_paths.update(c.file.path for c in ordered)

    return DiskModelDuplicateReport(
        groups=groups,
        duplicate_paths=all_dup_paths,
        all_involved_paths=all_involved_paths,
    )


def quarantine_disk_model_duplicates(
    groups: Sequence[DiskModelDuplicateGroup],
    quarantine_root: Path | str,
    *,
    all_tasks: Sequence[TaskRecord] = (),
    active_package_root: Optional[Path | str] = None,
    prune_empty_source_dirs: bool = True,
    stop_roots: Sequence[Path | str] = (),
) -> QuarantineReport:
    """Safely move duplicate on-disk 3D models & engineering drawings into a reversible quarantine batch."""
    report = QuarantineReport()
    if not groups:
        return report

    q_root = Path(quarantine_root).resolve()

    # Pass 1: Protect EVERY group's canonical_path unconditionally (order-independent).
    canonical_norms: Set[str] = set()
    for grp in groups:
        if grp.canonical_path:
            nk = _norm_path_key(grp.canonical_path)
            if nk:
                canonical_norms.add(nk)
            ak = _abs_norm_key(grp.canonical_path)
            if ak:
                canonical_norms.add(ak)

    # Unconditionally protect ALL original task source blueprint inputs so Tab 2 can never move them.
    protected_source_norms: Set[str] = set()
    for t in all_tasks:
        for attr in _TASK_SOURCE_INPUT_ATTRS:
            raw = (getattr(t, attr, "") or "").strip()
            if not raw:
                continue
            nk = _norm_path_key(raw)
            if nk:
                protected_source_norms.add(nk)
            ak = _abs_norm_key(raw)
            if ak:
                protected_source_norms.add(ak)

    batch_dir = _new_batch_dir_path(q_root)
    seen_moved_norms: Set[str] = set()
    recorded_shared: Set[str] = set()
    recorded_missing: Set[str] = set()

    for grp in groups:
        master_dno = _extract_disk_model_drawing_no(grp.canonical_path) if grp.canonical_path else ""
        for raw_dup in grp.duplicate_paths:
            cleaned = (raw_dup or "").strip()
            if not cleaned:
                continue

            if _is_link_or_reparse_point(cleaned):
                report.skipped_locked.append((cleaned, "跳过符号链接或联接点（安全保护）"))
                continue

            nk = _norm_path_key(cleaned)
            ak = _abs_norm_key(cleaned)
            if nk and nk in seen_moved_norms:
                continue

            if (
                (nk and nk in canonical_norms)
                or (ak and ak in canonical_norms)
                or (nk and nk in protected_source_norms)
                or (ak and ak in protected_source_norms)
            ):
                key = nk or ak or cleaned
                if key not in recorded_shared:
                    recorded_shared.add(key)
                    report.skipped_shared.append(cleaned)
                continue

            src_path = Path(cleaned)
            try:
                exists = src_path.exists()
            except OSError as exc:
                report.skipped_locked.append((cleaned, str(exc)))
                continue

            if not exists:
                key = nk or ak or cleaned
                if key not in recorded_missing:
                    recorded_missing.add(key)
                    report.skipped_missing.append(cleaned)
                continue

            if not src_path.is_file() or _is_path_inside(src_path, q_root):
                continue

            try:
                resolved_src = src_path.resolve()
                file_md5, file_size, _mtime_ns = _compute_file_md5(resolved_src)
                parent_hint = _sanitize_path_segment(resolved_src.parent.name or grp.group_id, fallback="models")
                dst_dir = batch_dir / _QUARANTINE_MODELS_SUBDIR / parent_hint
                dst_path = _allocate_unique_dest(dst_dir, resolved_src.name)
                _safe_move_file(resolved_src, dst_path)
            except (PermissionError, OSError) as exc:
                report.skipped_locked.append((cleaned, str(exc)))
                continue

            entry = QuarantineFileEntry(
                category="model_3d_or_drawing",
                original_path=str(resolved_src),
                quarantined_path=str(dst_path.resolve()),
                file_size=file_size,
                file_md5=file_md5,
                task_id="",
                drawing_number=_extract_disk_model_drawing_no(str(resolved_src)),
                group_id=grp.group_id,
                master_drawing_number=master_dno,
                master_path=grp.canonical_path,
            )
            report.moved_entries.append(entry)
            if nk:
                seen_moved_norms.add(nk)
            if ak:
                seen_moved_norms.add(ak)

    if report.moved_entries:
        if prune_empty_source_dirs and not _is_legacy_quarantine_root_path(q_root):
            eff_stop_roots: List[Path | str] = list(stop_roots)
            if not eff_stop_roots and active_package_root is None:
                eff_stop_roots.append(q_root.parent)
            report.removed_empty_dirs = _prune_moved_file_parents(
                [e.original_path for e in report.moved_entries],
                quarantine_root=q_root,
                active_package_root=active_package_root,
                stop_roots=eff_stop_roots,
            )
        manifest_path = _write_quarantine_manifest(
            batch_dir,
            q_root,
            report.moved_entries,
            active_package_root=active_package_root,
            reason="dedup_disk_models",
            removed_empty_dirs=report.removed_empty_dirs,
        )
        report.batch_dir = str(batch_dir.resolve())
        report.manifest_path = str(manifest_path.resolve())
    else:
        _prune_empty_dirs(batch_dir, remove_root_if_empty=True)
        report.batch_dir = ""
        report.manifest_path = ""

    return report


def _scan_batches_in_root(
    root_path: Path | str,
    *,
    source_root_kind: str,
) -> List[Dict[str, Any]]:
    if not root_path or not str(root_path).strip():
        return []
    q_root = Path(str(root_path).strip())
    if not q_root.is_dir() or _is_link_or_reparse_point(q_root):
        return []

    batches: List[Dict[str, Any]] = []
    try:
        with os.scandir(q_root) as entries:
            dir_entries = list(entries)
    except OSError:
        return []

    for entry in dir_entries:
        b_path = Path(entry.path)
        if _is_link_or_reparse_point(b_path):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue

        manifest_path = _find_batch_manifest(b_path)
        if manifest_path is None:
            continue

        try:
            raw_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("跳过损坏的回收站/隔离清单 %s: %s", manifest_path, exc)
            continue

        if not isinstance(raw_data, dict):
            continue
        raw_entries = raw_data.get("entries")
        if not isinstance(raw_entries, list):
            continue

        b_resolved = b_path.resolve()
        manifest_resolved = manifest_path.resolve()
        total_count = 0
        restorable_count = 0
        source_count = 0
        model_count = 0
        total_bytes = 0
        valid_entries: List[Dict[str, Any]] = []

        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            total_count += 1
            valid_entries.append(item)
            cat = str(item.get("category") or "")
            if cat == "source_drawing":
                source_count += 1
            elif cat == "model_3d_or_drawing":
                model_count += 1
            try:
                total_bytes += max(0, int(item.get("file_size") or 0))
            except (TypeError, ValueError):
                pass

            q_raw = str(item.get("quarantined_path") or "").strip()
            if not q_raw or "\x00" in q_raw or ".." in Path(q_raw).parts:
                continue
            q_cand = Path(q_raw)
            if not q_cand.is_absolute():
                q_cand = b_resolved / q_cand
            if _is_link_or_reparse_point(q_cand) or _has_symlink_component_under(b_resolved, q_cand):
                continue
            try:
                q_res = q_cand.resolve()
            except (OSError, ValueError):
                continue
            if (
                q_res.is_relative_to(b_resolved)
                and q_res != b_resolved
                and q_res != manifest_resolved
                and not _has_symlink_component_under(b_resolved, q_res)
                and q_res.is_file()
            ):
                restorable_count += 1

        raw_removed_dirs = raw_data.get("removed_empty_dirs")
        removed_dirs = (
            [str(d) for d in raw_removed_dirs if isinstance(d, str) and d.strip()]
            if isinstance(raw_removed_dirs, list)
            else []
        )
        raw_snaps = raw_data.get("task_snapshots")
        has_snaps = isinstance(raw_snaps, list) and len(raw_snaps) > 0

        batches.append(
            {
                "batch_dir": str(b_resolved),
                "batch_name": str(raw_data.get("batch_name") or b_resolved.name),
                "created_at": str(raw_data.get("created_at") or ""),
                "total_count": total_count,
                "entry_count": total_count,
                "restorable_count": restorable_count,
                "source_count": source_count,
                "model_count": model_count,
                "total_bytes": total_bytes,
                "source_root_kind": source_root_kind,
                "manifest_name": manifest_path.name,
                "reason": str(raw_data.get("reason") or "dedup"),
                "removed_empty_dirs": removed_dirs,
                "entries": valid_entries,
                "has_task_snapshots": has_snaps,
            }
        )

    batches.sort(key=lambda item: (item["created_at"], item["batch_name"]), reverse=True)
    return batches


def list_quarantine_batches(quarantine_root: Path | str) -> List[Dict[str, Any]]:
    """List quarantine or trash batches under `quarantine_root`, newest-first, skipping corrupt/linked dirs."""
    if not quarantine_root or not str(quarantine_root).strip():
        return []
    q_root = Path(str(quarantine_root).strip())
    kind = "trash" if _is_trash_root_path(q_root) else "legacy_quarantine"
    return _scan_batches_in_root(q_root, source_root_kind=kind)


def list_trash_batches(
    trash_root: Path | str,
    *,
    legacy_quarantine_root: Optional[Path | str] = None,
) -> List[Dict[str, Any]]:
    """Return unified Trash + optional legacy Quarantine batch listing, newest-first."""
    combined: List[Dict[str, Any]] = []
    seen_dirs: Set[str] = set()
    for item in _scan_batches_in_root(trash_root, source_root_kind="trash"):
        key = _norm_path_key(item["batch_dir"])
        if key not in seen_dirs:
            seen_dirs.add(key)
            combined.append(item)
    if legacy_quarantine_root is not None and str(legacy_quarantine_root).strip():
        for item in _scan_batches_in_root(legacy_quarantine_root, source_root_kind="legacy_quarantine"):
            key = _norm_path_key(item["batch_dir"])
            if key not in seen_dirs:
                seen_dirs.add(key)
                combined.append(item)
    combined.sort(key=lambda item: (item["created_at"], item["batch_name"]), reverse=True)
    return combined


def _recreate_removed_empty_dirs(
    raw_dirs: Any,
    *,
    allowed_root: Optional[Path | str] = None,
) -> List[str]:
    """Safely recreate recorded emptied directories strictly inside `allowed_root`."""
    if not isinstance(raw_dirs, list) or not raw_dirs:
        return []
    if allowed_root is None or not str(allowed_root).strip():
        return []
    try:
        root_cand = Path(str(allowed_root).strip())
        if not root_cand.is_absolute() or _is_link_or_reparse_point(root_cand) or _has_reparse_ancestor(root_cand):
            return []
        root_resolved = root_cand.resolve()
        if _is_filesystem_root(root_resolved):
            return []
    except (OSError, ValueError):
        return []

    recreated: List[str] = []
    for raw_dir in raw_dirs:
        if not isinstance(raw_dir, str):
            continue
        cleaned = raw_dir.strip()
        if not cleaned or "\x00" in cleaned:
            continue
        p = Path(cleaned)
        if not p.is_absolute() or ".." in p.parts or _is_filesystem_root(p):
            continue
        if _is_link_or_reparse_point(p) or _has_reparse_ancestor(p):
            continue
        try:
            resolved = p.resolve()
        except (OSError, ValueError):
            continue
        if _is_filesystem_root(resolved):
            continue
        if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
            continue
        try:
            if not resolved.exists():
                resolved.mkdir(parents=True, exist_ok=True)
                recreated.append(str(resolved))
        except OSError:
            continue
    return recreated


def restore_quarantine_batch(
    batch_dir: Path | str,
    *,
    allowed_root: Optional[Path | str] = None,
) -> RestoreQuarantineReport:
    """Safely restore trashed/quarantined files back to original paths with traversal & conflict guards."""
    b_path = Path(str(batch_dir or "").strip())
    report = RestoreQuarantineReport(batch_dir=str(b_path))

    if not str(b_path) or _is_link_or_reparse_point(b_path) or not b_path.is_dir():
        report.failed.append((str(b_path), "批次目录不存在或为非法符号链接/联接点"))
        return report

    b_root = b_path.resolve()
    report.batch_dir = str(b_root)
    manifest_path = _find_batch_manifest(b_root)
    if manifest_path is None:
        report.failed.append(
            (str(b_root), f"缺少有效的清单文件 ({TRASH_MANIFEST_NAME} / {QUARANTINE_MANIFEST_NAME})")
        )
        return report

    manifest_resolved = manifest_path.resolve()
    try:
        raw_data = json.loads(manifest_resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        report.failed.append((str(manifest_resolved), f"无法解析清单：{exc}"))
        return report

    if not isinstance(raw_data, dict) or not isinstance(raw_data.get("entries"), list):
        report.failed.append((str(manifest_resolved), "清单格式无效（缺少 entries 列表）"))
        return report

    # Never trust `active_package_root` from inside the manifest; derive from batch location if not supplied.
    eff_allowed_root: Optional[Path] = None
    if allowed_root is not None and str(allowed_root).strip():
        eff_allowed_root = Path(str(allowed_root).strip())
    elif b_root.parent != b_root and b_root.parent.parent != b_root.parent:
        cand_root = b_root.parent.parent
        if not _is_filesystem_root(cand_root) and not _is_link_or_reparse_point(cand_root):
            eff_allowed_root = cand_root

    _recreate_removed_empty_dirs(
        raw_data.get("removed_empty_dirs"),
        allowed_root=eff_allowed_root,
    )

    remaining_entries: List[Any] = []

    for item in raw_data["entries"]:
        if not isinstance(item, dict):
            report.failed.append(("", "清单包含非对象条目"))
            remaining_entries.append(item)
            continue

        q_raw = str(item.get("quarantined_path") or "").strip()
        orig_raw = str(item.get("original_path") or "").strip()

        # 1. Strict quarantined_path containment & symlink validation
        if not q_raw or "\x00" in q_raw or ".." in Path(q_raw).parts:
            report.failed.append((q_raw or "<empty>", "回收站/隔离文件路径无效或包含目录穿越段"))
            remaining_entries.append(item)
            continue

        q_cand = Path(q_raw)
        if not q_cand.is_absolute():
            q_cand = b_root / q_cand

        if _is_link_or_reparse_point(q_cand) or _has_symlink_component_under(b_root, q_cand):
            report.failed.append((q_raw, "路径为符号链接/联接点或越出批次目录，拒绝还原"))
            remaining_entries.append(item)
            continue

        try:
            q_resolved = q_cand.resolve()
        except (OSError, ValueError) as exc:
            report.failed.append((q_raw, f"路径解析失败：{exc}"))
            remaining_entries.append(item)
            continue

        if (
            not q_resolved.is_relative_to(b_root)
            or q_resolved == b_root
            or q_resolved == manifest_resolved
            or _has_symlink_component_under(b_root, q_resolved)
        ):
            report.failed.append((q_raw, "路径越界：拒绝还原批次目录之外的文件"))
            remaining_entries.append(item)
            continue

        # 2. Strict original_path validation
        if not orig_raw or "\x00" in orig_raw:
            report.failed.append((orig_raw or "<empty>", "原始路径为空或包含非法字符"))
            remaining_entries.append(item)
            continue
        orig_path = Path(orig_raw)
        if not orig_path.is_absolute() or ".." in orig_path.parts:
            report.failed.append((orig_raw, "原始路径不是合法绝对路径或包含目录穿越段"))
            remaining_entries.append(item)
            continue

        if _is_link_or_reparse_point(orig_path):
            report.failed.append((orig_raw, "原始目标路径为符号链接或联接点，拒绝覆盖"))
            remaining_entries.append(item)
            continue

        # 3. Check quarantined source exists
        if not q_resolved.exists():
            report.skipped_missing.append(q_raw)
            remaining_entries.append(item)
            continue
        if not q_resolved.is_file():
            report.failed.append((q_raw, "路径不是常规文件"))
            remaining_entries.append(item)
            continue

        # 4. Never overwrite existing target file
        if orig_path.exists():
            report.skipped_conflict.append((orig_raw, q_raw))
            remaining_entries.append(item)
            continue

        if _has_reparse_ancestor(orig_path):
            report.failed.append((orig_raw, "目标路径包含符号链接或联接点祖先目录，拒绝写入"))
            remaining_entries.append(item)
            continue

        # 5. Safe move back
        try:
            orig_path.parent.mkdir(parents=True, exist_ok=True)
            _safe_move_file(q_resolved, orig_path)
            report.restored_count += 1
        except (PermissionError, OSError) as exc:
            report.failed.append((orig_raw, str(exc)))
            remaining_entries.append(item)

    # Prune empty subdirectories and atomically update or retire manifest
    _prune_empty_dirs(b_root, remove_root_if_empty=False)
    if len(remaining_entries) == 0:
        try:
            if manifest_resolved.exists():
                manifest_resolved.unlink()
        except OSError as exc:
            report.failed.append((str(manifest_resolved), f"清理清单失败：{exc}"))
        _prune_empty_dirs(b_root, remove_root_if_empty=True)
    else:
        raw_data["entries"] = remaining_entries
        raw_data["updated_at"] = _now_iso()
        try:
            atomic_write_text(
                manifest_resolved,
                json.dumps(raw_data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            report.failed.append((str(manifest_resolved), f"更新清单失败：{exc}"))

    return report


def _safe_rmtree_verified(target_dir: Path) -> Tuple[int, int, List[str]]:
    """Remove `target_dir` bottom-up without following symlinks/junctions; return (files_del, bytes_del, errors)."""
    files_del = 0
    bytes_del = 0
    errors: List[str] = []
    if _is_link_or_reparse_point(target_dir):
        return 0, 0, [f"拒绝删除符号链接或联接点：{target_dir}"]
    for cur_dir, dirnames, filenames in os.walk(target_dir, topdown=False, followlinks=False):
        cur_p = Path(cur_dir)
        if _is_link_or_reparse_point(cur_p):
            errors.append(f"跳过符号链接/联接点目录：{cur_p}")
            continue
        for fn in filenames:
            fp = cur_p / fn
            if _is_link_or_reparse_point(fp):
                errors.append(f"跳过符号链接/联接点文件：{fp}")
                continue
            try:
                sz = int(fp.lstat().st_size)
                fp.unlink()
                files_del += 1
                bytes_del += sz
            except OSError as exc:
                errors.append(f"{fp}: {exc}")
        for dn in dirnames:
            dp = cur_p / dn
            if _is_link_or_reparse_point(dp):
                continue
            try:
                dp.rmdir()
            except OSError as exc:
                errors.append(f"{dp}: {exc}")
    try:
        target_dir.rmdir()
    except OSError as exc:
        errors.append(f"{target_dir}: {exc}")
    return files_del, bytes_del, errors


def empty_trash_batch(
    batch_dir: Path | str,
    allowed_roots: Sequence[Path | str],
) -> Dict[str, Any]:
    """Permanently delete a single Trash/Quarantine batch strictly contained inside `allowed_roots`."""
    raw_batch = str(batch_dir or "").strip()
    result: Dict[str, Any] = {
        "status": "error",
        "batch_dir": raw_batch,
        "deleted_files": 0,
        "deleted_bytes": 0,
        "errors": [],
    }
    if not raw_batch or "\x00" in raw_batch:
        result["errors"].append("批次路径为空或包含非法字符")
        return result

    b_cand = Path(raw_batch)
    if not b_cand.is_absolute() or ".." in b_cand.parts:
        result["errors"].append("批次路径必须是无穿越段的绝对路径")
        return result
    if _is_link_or_reparse_point(b_cand) or _has_reparse_ancestor(b_cand):
        result["errors"].append("拒绝删除符号链接、联接点或其子路径")
        return result
    if not b_cand.is_dir():
        result["errors"].append(f"批次目录不存在：{raw_batch}")
        return result

    try:
        b_res = b_cand.resolve()
    except (OSError, ValueError) as exc:
        result["errors"].append(f"批次路径解析失败：{exc}")
        return result

    matched_root: Optional[Path] = None
    for raw_root in allowed_roots:
        if not raw_root or not str(raw_root).strip():
            continue
        r_cand = Path(str(raw_root).strip())
        if _is_link_or_reparse_point(r_cand):
            continue
        try:
            r_res = r_cand.resolve()
        except (OSError, ValueError):
            continue
        if _is_filesystem_root(r_res):
            continue
        if b_res != r_res and b_res.is_relative_to(r_res) and not _has_symlink_component_under(r_res, b_res):
            matched_root = r_res
            break

    if matched_root is None:
        result["errors"].append(f"安全拒绝：路径不在允许的回收站/隔离区目录内：{b_res}")
        return result

    if b_res.parent != matched_root:
        result["errors"].append(f"安全拒绝：只能清空回收站/隔离区的一级批次目录：{b_res}")
        return result

    files_del, bytes_del, errs = _safe_rmtree_verified(b_res)
    result["batch_dir"] = str(b_res)
    result["deleted_files"] = files_del
    result["deleted_bytes"] = bytes_del
    result["errors"] = errs
    result["status"] = "ok" if not errs else ("partial" if files_del > 0 else "error")
    return result


def empty_all_trash(
    trash_root: Path | str,
    *,
    legacy_quarantine_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Permanently delete all verified Trash (and optional legacy Quarantine) batches."""
    allowed_roots: List[Path] = []
    for cand in (trash_root, legacy_quarantine_root):
        if cand is not None and str(cand).strip():
            p = Path(str(cand).strip())
            if not _is_link_or_reparse_point(p):
                allowed_roots.append(p.resolve())

    batches = list_trash_batches(trash_root, legacy_quarantine_root=legacy_quarantine_root)
    deleted_batches = 0
    deleted_files = 0
    deleted_bytes = 0
    errors: List[str] = []

    for info in batches:
        b_dir = str(info.get("batch_dir") or "")
        res = empty_trash_batch(b_dir, allowed_roots)
        deleted_files += int(res.get("deleted_files") or 0)
        deleted_bytes += int(res.get("deleted_bytes") or 0)
        if res.get("status") == "ok":
            deleted_batches += 1
        errors.extend(str(e) for e in (res.get("errors") or ()))

    return {
        "status": "ok" if not errors else ("partial" if deleted_batches > 0 or deleted_files > 0 else "error"),
        "deleted_batches": deleted_batches,
        "deleted_files": deleted_files,
        "deleted_bytes": deleted_bytes,
        "errors": errors,
    }
