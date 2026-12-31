"""Headless 3-tier drawing deduplication and canonical spec reuse utilities."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Literal, Sequence, Set, Tuple

from .config import canonicalize_path
from .excel_tracker import is_placeholder_drawing_no, normalize_drawing_no
from .schemas import TaskRecord, is_qa_passed, normalize_task_tags

MatchTier = Literal["exact_md5", "same_drawing_no", "same_filename"]

DUPLICATE_TAG: str = "重复图纸"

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
