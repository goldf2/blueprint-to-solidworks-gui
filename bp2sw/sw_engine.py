"""
SolidWorks 2016–2026 COM Parametric Modeling & GB Engineering Drawing Engine.

Battle-tested against Chinese SolidWorks 2016–2026 (v24–v34):
- Safe CDispatch unwrap helper (never calls CDispatch.__call__ or bool())
- AddToDB=True during sketches to prevent UI snapping bugs
- Auto-resolves localized view names (*前视/*左视/*等轴测 or *Front/*Left/*Isometric)
- Full Section View A-A, ModelToViewTransform exact dimensioning, GB $PRPSHEET title blocks
"""

from __future__ import annotations

from contextlib import contextmanager
import ast
import functools
import logging
import math
import os
import re
import stat
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

try:
    import pythoncom
    import win32com.client
except ImportError:
    pythoncom = None  # type: ignore[assignment]
    win32com = None  # type: ignore[assignment]

_COM_UNAVAILABLE_MSG = (
    "当前系统不支持本地 SolidWorks COM 接口（仅支持 Windows），"
    "请在设置中切换为「远程 SW 建模机」或「无 SW 模式」。"
)


def _require_sw_com() -> None:
    if pythoncom is None or win32com is None:
        raise RuntimeError(_COM_UNAVAILABLE_MSG)

try:
    import winreg
except ImportError:
    winreg = None

logger = logging.getLogger(__name__)

from .cad_ingest import _is_frame_insert
from .config import (
    SW_PREFERRED_VERSIONS,
    SW_SUPPORTED_YEARS,
    AppConfig,
    detect_solidworks_templates,
    solidworks_major_from_year,
    solidworks_year_from_revision,
    solidworks_year_from_template_path,
)
from .schemas import (
    BlueprintSpec,
    BushingOrFlangeSpec,
    DrawingDimensionItem,
    DrawingViewPlan,
    PlateSpec,
    ProfileTubeSpec,
    ShaftOrBoltSpec,
    VPulleySpec,
    format_non_part_skip_reason,
    is_non_part_spec,
)

MAT_DB = "solidworks materials.sldmat"

SW_PROG_IDS: Tuple[str, ...] = (
    "SldWorks.Application",
    "SldWorks.Application.34",  # SolidWorks 2026
    "SldWorks.Application.33",  # SolidWorks 2025
    "SldWorks.Application.32",  # SolidWorks 2024
    "SldWorks.Application.31",  # SolidWorks 2023
    "SldWorks.Application.30",  # SolidWorks 2022
    "SldWorks.Application.29",  # SolidWorks 2021
    "SldWorks.Application.28",  # SolidWorks 2020
    "SldWorks.Application.27",  # SolidWorks 2019
    "SldWorks.Application.26",  # SolidWorks 2018
    "SldWorks.Application.25",  # SolidWorks 2017
    "SldWorks.Application.24",  # SolidWorks 2016
)


def resolve_sw_prog_ids(preferred_version: str = "auto") -> Tuple[str, ...]:
    """Return target COM ProgID tuple for 'auto' or a pinned SolidWorks year ('2016'..'2026')."""
    cleaned = str(preferred_version or "").strip().lower()
    if not cleaned or cleaned == "auto" or cleaned not in SW_PREFERRED_VERSIONS:
        return SW_PROG_IDS
    major = solidworks_major_from_year(int(cleaned))
    if major is None:
        return SW_PROG_IDS
    return (f"SldWorks.Application.{major}",)
_SW_DEFAULT_TEMPLATE_PART = 8      # swDefaultTemplatePart
_SW_DEFAULT_TEMPLATE_DRAWING = 10  # swDefaultTemplateDrawing
_SW_INPUT_DIM_VAL_ON_CREATE = 10   # swUserPreferenceToggle_e.swInputDimValOnCreate
_SW_VIEW_SKETCHES = 198            # swUserPreferenceToggle_e.swViewSketches
_SW_SAVE_AS_OPTIONS_SILENT = 1     # swSaveAsOptions_e.swSaveAsOptions_Silent
_SW_DOC_TYPES: Tuple[int, ...] = (1, 2, 3)  # Part, Assembly, Drawing

_NON_SOLID_FEATURE_TYPES: FrozenSet[str] = frozenset(
    {
        "ProfileFeature",
        "OriginProfileFeature",
        "RefPlane",
        "RefAxis",
        "RefPoint",
        "CoordinateSystem",
        "HistoryFolder",
        "FavoriteFolder",
        "SelectionSetFolder",
        "SensorFolder",
        "CommentsFolder",
        "DetailCabinet",
        "SurfaceBodyFolder",
        "SolidBodyFolder",
        "CutListFolder",
        "MaterialFolder",
        "EnvFolder",
        "DocsFolder",
        "EqnFolder",
    }
)

_SUMMARY_CALLOUT_RE = re.compile(
    r"(?:(?:\d+\s*[×xX]\s*)?(?:M\d+(?:\.\d+)?(?:\s*[×xX]\s*\d+(?:\.\d+)?)?|[Ø∅⌀Φ]\s*\d+(?:\.\d+)?(?:\s*[Hhgfjs]\d+)?|R\d+(?:\.\d+)?|C\d+(?:\.\d+)?))"
)


def _extract_fallback_drawing_annotations(
    spec: BlueprintSpec,
    bbox_mm: Tuple[float, float, float],
) -> List[DrawingDimensionItem]:
    """Deterministically derive 2D drawing annotation items from spec + B-Rep bounding box.

    Used when AI responses omit `drawing_annotations` so legacy tasks still get full
    envelope, bore, hole, thread, keyway, groove, step, chamfer, and roughness callouts.
    """
    items: List[DrawingDimensionItem] = []
    seen_keys: Set[str] = set()

    def _add(
        label: str,
        *,
        view: str = "front",
        dim_type: str = "linear",
        value_mm: Optional[float] = None,
        tolerance: str = "",
        count_prefix: str = "",
        notes: str = "",
    ) -> None:
        cleaned = str(label or "").strip()
        if not cleaned:
            return
        key = f"{view}|{dim_type}|{count_prefix}|{cleaned}|{tolerance}".lower()
        if key in seen_keys:
            return
        seen_keys.add(key)
        items.append(
            DrawingDimensionItem(
                label=cleaned,
                view=view,
                dim_type=dim_type,
                value_mm=value_mm,
                tolerance=tolerance,
                count_prefix=count_prefix,
                notes=notes,
            )
        )

    dx, dy, dz = (
        float(bbox_mm[0]) if bbox_mm and len(bbox_mm) >= 1 and math.isfinite(bbox_mm[0]) else 0.0,
        float(bbox_mm[1]) if bbox_mm and len(bbox_mm) >= 2 and math.isfinite(bbox_mm[1]) else 0.0,
        float(bbox_mm[2]) if bbox_mm and len(bbox_mm) >= 3 and math.isfinite(bbox_mm[2]) else 0.0,
    )

    if spec.category == "plate_with_holes" and spec.plate is not None:
        p = spec.plate
        _add(f"{p.length_mm:g}", view="front", dim_type="linear", value_mm=p.length_mm, notes="总长")
        _add(f"{p.width_mm:g}", view="front", dim_type="linear", value_mm=p.width_mm, notes="总宽")
        _add(f"t={p.thickness_mm:g}", view="right", dim_type="linear", value_mm=p.thickness_mm, notes="板厚")
        if p.corner_chamfer_mm > 0.01:
            _add(f"C{p.corner_chamfer_mm:g}", view="front", dim_type="chamfer", value_mm=p.corner_chamfer_mm, notes="倒角")
        if p.corner_fillet_mm > 0.01:
            _add(f"R{p.corner_fillet_mm:g}", view="front", dim_type="radius", value_mm=p.corner_fillet_mm, notes="圆角")
        hole_groups: Dict[Tuple[float, bool, float], int] = {}
        for h in p.holes:
            d_val = round(float(h.diameter_mm), 3)
            thru = bool(h.through_all or not h.depth_mm)
            dep = 0.0 if thru else round(float(h.depth_mm or 0.0), 3)
            hole_groups[(d_val, thru, dep)] = hole_groups.get((d_val, thru, dep), 0) + 1
        for (d_val, thru, dep), cnt in hole_groups.items():
            prefix = f"{cnt}×" if cnt > 1 else ""
            dep_note = "贯穿" if thru else f"深{dep:g}"
            _add(f"Φ{d_val:g}", view="front", dim_type="diameter", value_mm=d_val, count_prefix=prefix, notes=dep_note)
        for sl in p.slots:
            slen = math.hypot(sl.x2_mm - sl.x1_mm, sl.y2_mm - sl.y1_mm)
            _add(f"槽{slen:g}×{sl.width_mm:g}", view="front", dim_type="linear", value_mm=sl.width_mm)

    elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt is not None:
        s = spec.shaft_or_bolt
        total_l = sum(st.length_mm for st in s.steps) or s.total_length_mm
        if total_l > 0:
            _add(f"L={total_l:g}", view="front", dim_type="linear", value_mm=total_l, notes="总长")
        if s.bore_diameter_mm > 0.05:
            _add(f"通孔Φ{s.bore_diameter_mm:g}", view="front", dim_type="diameter", value_mm=s.bore_diameter_mm)
        for idx, st in enumerate(s.steps, start=1):
            if st.is_threaded:
                lbl = st.thread_spec or f"M{st.diameter_mm:g}"
                _add(lbl, view="front", dim_type="thread", value_mm=st.diameter_mm, tolerance=st.tolerance or "")
            else:
                _add(f"Φ{st.diameter_mm:g}", view="front", dim_type="diameter", value_mm=st.diameter_mm, tolerance=st.tolerance or "")
            _add(f"{st.length_mm:g}", view="front", dim_type="linear", value_mm=st.length_mm, notes=f"段{idx}长")
            if st.left_chamfer_mm > 0.01:
                _add(f"C{st.left_chamfer_mm:g}", view="front", dim_type="chamfer", value_mm=st.left_chamfer_mm)
            if st.right_chamfer_mm > 0.01:
                _add(f"C{st.right_chamfer_mm:g}", view="front", dim_type="chamfer", value_mm=st.right_chamfer_mm)
        for wf in s.wrench_flats:
            if wf.across_flats_mm > 0:
                _add(f"S{wf.across_flats_mm:g}", view="front", dim_type="linear", value_mm=wf.across_flats_mm, notes="扳手扁方")
        for eh in s.end_bolt_holes:
            if eh.count > 0 and eh.diameter_mm > 0:
                prefix = f"{eh.count}×" if eh.count > 1 else ""
                lbl = eh.thread_spec or f"Φ{eh.diameter_mm:g}"
                note = f"深{eh.depth_mm:g}" + (f" PCD Φ{eh.pcd_mm:g}" if eh.pcd_mm > 0.1 else "")
                _add(lbl, view="right", dim_type="thread" if eh.thread_spec else "diameter", value_mm=eh.diameter_mm, count_prefix=prefix, notes=note)
        for rh in s.radial_holes:
            if rh.diameter_mm > 0:
                dep_note = "贯穿" if (rh.through_all or not rh.depth_mm) else f"深{rh.depth_mm:g}"
                _add(f"径向Φ{rh.diameter_mm:g}", view="front", dim_type="diameter", value_mm=rh.diameter_mm, notes=dep_note)

    elif spec.category == "v_pulley" and spec.v_pulley is not None:
        vp = spec.v_pulley
        _add(f"Φ{vp.outer_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=vp.outer_diameter_mm, notes="外径da")
        _add(f"Φ{vp.pitch_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=vp.pitch_diameter_mm, notes="基准径dd")
        _add(f"Φ{vp.root_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=vp.root_diameter_mm, notes="槽底径df")
        if vp.hub_diameter_mm > 0:
            _add(f"Φ{vp.hub_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=vp.hub_diameter_mm, notes="轮毂径")
        _add(f"Φ{vp.bore_diameter_mm:g}", view="end", dim_type="diameter", value_mm=vp.bore_diameter_mm, tolerance=vp.bore_tolerance, notes="内孔")
        _add(f"{vp.total_width_mm:g}", view="section_aa", dim_type="linear", value_mm=vp.total_width_mm, notes="总宽")
        _add(f"{vp.rim_width_mm:g}", view="section_aa", dim_type="linear", value_mm=vp.rim_width_mm, notes="轮缘宽")
        _add(f"{vp.groove_count}槽 {vp.groove_angle_deg:g}°", view="section_aa", dim_type="angle", tolerance=vp.groove_angle_tol)
        _add(f"槽距{vp.groove_pitch_mm:g}", view="section_aa", dim_type="linear", value_mm=vp.groove_pitch_mm, tolerance=vp.groove_pitch_tol)
        _add(f"槽宽bd={vp.datum_width_mm:g}", view="section_aa", dim_type="linear", value_mm=vp.datum_width_mm)
        if vp.keyway_width_mm > 0.1:
            _add(f"键槽宽{vp.keyway_width_mm:g}", view="end", dim_type="linear", value_mm=vp.keyway_width_mm, tolerance=vp.keyway_width_tol)
        if vp.keyway_total_height_mm > vp.bore_diameter_mm:
            _add(f"键槽总高{vp.keyway_total_height_mm:g}", view="end", dim_type="linear", value_mm=vp.keyway_total_height_mm, tolerance=vp.keyway_height_tol)

    elif spec.category == "bushing_or_flange" and spec.bushing_or_flange is not None:
        bf = spec.bushing_or_flange
        _add(f"Φ{bf.outer_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=bf.outer_diameter_mm, notes="外径")
        if bf.bore_diameter_mm > 0.1:
            _add(f"Φ{bf.bore_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=bf.bore_diameter_mm, notes="内孔")
        _add(f"{bf.total_length_mm:g}", view="section_aa", dim_type="linear", value_mm=bf.total_length_mm, notes="总长")
        if bf.hub_diameter_mm > 0.1 and bf.hub_length_mm > 0.1:
            _add(f"Φ{bf.hub_diameter_mm:g}", view="section_aa", dim_type="diameter", value_mm=bf.hub_diameter_mm, notes="凸台径")
            _add(f"{bf.hub_length_mm:g}", view="section_aa", dim_type="linear", value_mm=bf.hub_length_mm, notes="凸台长")
        if bf.bolt_hole_count > 0 and bf.bolt_hole_diameter_mm > 0:
            _add(
                f"Φ{bf.bolt_hole_diameter_mm:g}",
                view="end",
                dim_type="diameter",
                value_mm=bf.bolt_hole_diameter_mm,
                count_prefix=f"{bf.bolt_hole_count}×" if bf.bolt_hole_count > 1 else "",
                notes=f"PCD Φ{bf.bolt_circle_diameter_mm:g}" if bf.bolt_circle_diameter_mm > 0 else "",
            )
        if bf.chamfer_mm > 0.01:
            _add(f"C{bf.chamfer_mm:g}", view="section_aa", dim_type="chamfer", value_mm=bf.chamfer_mm)
        if bf.bore_fillet_mm > 0.01:
            _add(f"R{bf.bore_fillet_mm:g}", view="section_aa", dim_type="radius", value_mm=bf.bore_fillet_mm, notes="内孔圆角")
        if bf.step_fillet_mm > 0.01:
            _add(f"R{bf.step_fillet_mm:g}", view="section_aa", dim_type="radius", value_mm=bf.step_fillet_mm, notes="台阶圆角")

    elif spec.category == "profile_tube" and spec.profile_tube is not None:
        pt = spec.profile_tube
        _add(f"{pt.width_mm:g}", view="right", dim_type="linear", value_mm=pt.width_mm, notes="截面宽")
        if pt.profile_type != "round_pipe":
            _add(f"{pt.height_mm:g}", view="right", dim_type="linear", value_mm=pt.height_mm, notes="截面高")
        _add(f"t={pt.wall_thickness_mm:g}", view="right", dim_type="linear", value_mm=pt.wall_thickness_mm, notes="壁厚")
        _add(f"L={pt.length_mm:g}", view="front", dim_type="linear", value_mm=pt.length_mm, notes="总长")
        if pt.holes:
            hole_groups_pt: Dict[float, int] = {}
            for h in pt.holes:
                dv = round(float(h.diameter_mm), 3)
                hole_groups_pt[dv] = hole_groups_pt.get(dv, 0) + 1
            for dv, cnt in hole_groups_pt.items():
                _add(f"Φ{dv:g}", view="front", dim_type="diameter", value_mm=dv, count_prefix=f"{cnt}×" if cnt > 1 else "")

    else:
        if dx > 0.05:
            _add(f"{dx:g}", view="front", dim_type="linear", value_mm=dx, notes="外形长X")
        if dy > 0.05:
            _add(f"{dy:g}", view="front", dim_type="linear", value_mm=dy, notes="外形高Y")
        if dz > 0.05:
            _add(f"{dz:g}", view="right", dim_type="linear", value_mm=dz, notes="外形深Z")
        summary_txt = str(spec.custom_geometry_summary or "")
        for token in _SUMMARY_CALLOUT_RE.findall(summary_txt)[:16]:
            tok = sanitize_sw_note_text(token.strip())
            if not tok:
                continue
            low_t = tok.upper()
            if "M" in low_t and not low_t.startswith(("Φ", "R", "C")):
                dt = "thread"
            elif low_t.startswith("R"):
                dt = "radius"
            elif low_t.startswith("C"):
                dt = "chamfer"
            elif "Φ" in tok:
                dt = "diameter"
            else:
                dt = "linear"
            _add(tok, view="front", dim_type=dt)

    # Always append envelope dimensions if parametric branch omitted any non-zero bbox axis
    if spec.category != "custom_script" and not items:
        if dx > 0.05:
            _add(f"{dx:g}", view="front", dim_type="linear", value_mm=dx, notes="外形X")
        if dy > 0.05:
            _add(f"{dy:g}", view="front", dim_type="linear", value_mm=dy, notes="外形Y")
        if dz > 0.05:
            _add(f"{dz:g}", view="right", dim_type="linear", value_mm=dz, notes="外形Z")

    safe_ra = normalize_roughness_to_gb(spec.default_roughness)
    _add(safe_ra, view="front", dim_type="roughness", notes="表面粗糙度")
    if spec.heat_treatment and spec.heat_treatment.strip():
        _add(sanitize_sw_note_text(spec.heat_treatment.strip()), view="front", dim_type="note")

    return items


class _DimensionSlotAllocator:
    """Tracks occupied sheet rectangles and allocates non-overlapping annotation slots in sheet mm.

    Returned coordinates `(x_mm, y_mm)` use SolidWorks note top-left anchor semantics:
    a box of `(width_mm, height_mm)` spans `[x_mm, x_mm + width_mm] x [y_mm - height_mm, y_mm]`.
    """

    def __init__(
        self,
        sheet_w_mm: float,
        sheet_h_mm: float,
        *,
        margin_left_mm: float = 25.0,
        margin_right_mm: float = 10.0,
        margin_top_mm: float = 10.0,
        margin_bottom_mm: float = 10.0,
        reserved_rects: Optional[List[Tuple[float, float, float, float]]] = None,
    ) -> None:
        self.sheet_w_mm = float(sheet_w_mm)
        self.sheet_h_mm = float(sheet_h_mm)
        self.min_x = float(margin_left_mm)
        self.max_x = max(self.min_x + 1.0, self.sheet_w_mm - float(margin_right_mm))
        self.min_y = float(margin_bottom_mm)
        self.max_y = max(self.min_y + 1.0, self.sheet_h_mm - float(margin_top_mm))
        self._occupied: List[Tuple[float, float, float, float]] = []
        if reserved_rects:
            for r in reserved_rects:
                self.reserve(r)

    @property
    def occupied_rects(self) -> List[Tuple[float, float, float, float]]:
        return list(self._occupied)

    def reserve(self, rect: Tuple[float, float, float, float]) -> None:
        if len(rect) != 4:
            return
        x0, y0, x1, y1 = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            return
        if x1 <= x0 or y1 <= y0:
            return
        self._occupied.append((x0, y0, x1, y1))

    @staticmethod
    def estimate_box(text: str, font_mm: float = 3.0) -> Tuple[float, float]:
        lines = (str(text or "").splitlines()) or [""]
        max_cols = max((_visual_str_cols(ln) for ln in lines), default=2.0)
        w = max(8.0, max_cols * font_mm * 0.85 + 2.5)
        h = max(font_mm * 1.4, len(lines) * font_mm * 1.55 + 1.8)
        return (w, h)

    def _in_bounds(self, x0: float, y0: float, x1: float, y1: float) -> bool:
        return (
            x0 >= self.min_x - 1e-6
            and y0 >= self.min_y - 1e-6
            and x1 <= self.max_x + 1e-6
            and y1 <= self.max_y + 1e-6
        )

    @staticmethod
    def _overlap_area(
        a: Tuple[float, float, float, float],
        b: Tuple[float, float, float, float],
    ) -> float:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        if ox <= 0.0 or oy <= 0.0:
            return 0.0
        return ox * oy

    def _total_overlap(self, rect: Tuple[float, float, float, float]) -> float:
        return sum(self._overlap_area(rect, occ) for occ in self._occupied)

    def _clamp_anchor(self, x: float, y: float, w: float, h: float) -> Tuple[float, float]:
        max_ax = max(self.min_x, self.max_x - w)
        min_ay = min(self.max_y, self.min_y + h)
        cx = max(self.min_x, min(max_ax, x))
        cy = max(min_ay, min(self.max_y, y))
        return (cx, cy)

    def _side_candidates(
        self,
        view_rect: Tuple[float, float, float, float],
        side: str,
        w: float,
        h: float,
        gap_mm: float,
        lane_step_mm: float,
        max_lanes: int,
    ) -> List[Tuple[float, float]]:
        vx0, vy0, vx1, vy1 = view_rect
        vxc = (vx0 + vx1) / 2.0
        vyc = (vy0 + vy1) / 2.0
        cands: List[Tuple[float, float]] = []
        side_low = (side or "top").strip().lower()
        for lane in range(max(1, max_lanes)):
            off = gap_mm + lane * lane_step_mm
            if side_low == "top":
                ay = vy1 + off + h
                for fx in (0.0, -0.45, 0.45, -0.9, 0.9):
                    cands.append((vxc - w / 2.0 + fx * max(w, (vx1 - vx0) * 0.45), ay))
            elif side_low == "bottom":
                ay = vy0 - off
                for fx in (0.0, -0.45, 0.45, -0.9, 0.9):
                    cands.append((vxc - w / 2.0 + fx * max(w, (vx1 - vx0) * 0.45), ay))
            elif side_low == "right":
                ax = vx1 + off
                for fy in (0.0, 0.45, -0.45, 0.9, -0.9):
                    cands.append((ax, vyc + h / 2.0 + fy * max(h, (vy1 - vy0) * 0.45)))
            else:  # left
                ax = vx0 - off - w
                for fy in (0.0, 0.45, -0.45, 0.9, -0.9):
                    cands.append((ax, vyc + h / 2.0 + fy * max(h, (vy1 - vy0) * 0.45)))
        return cands

    def allocate(
        self,
        view_rect_mm: Tuple[float, float, float, float],
        side: str,
        width_mm: float,
        height_mm: float,
        *,
        gap_mm: float = 4.0,
        lane_step_mm: float = 6.5,
        pad_mm: float = 1.5,
        max_lanes: int = 8,
    ) -> Tuple[float, float]:
        w = max(1.0, float(width_mm))
        h = max(1.0, float(height_mm))
        pref = (side or "top").strip().lower()
        side_order = [pref] + [s for s in ("top", "bottom", "right", "left") if s != pref]

        best_anchor: Optional[Tuple[float, float]] = None
        best_score = float("inf")

        for s_name in side_order:
            for ax, ay in self._side_candidates(view_rect_mm, s_name, w, h, gap_mm, lane_step_mm, max_lanes):
                x0, y0, x1, y1 = ax, ay - h, ax + w, ay
                if not self._in_bounds(x0, y0, x1, y1):
                    continue
                padded = (x0 - pad_mm, y0 - pad_mm, x1 + pad_mm, y1 + pad_mm)
                ov = self._total_overlap(padded)
                if ov <= 1e-6:
                    self.reserve(padded)
                    return (ax, ay)
                raw_ov = self._total_overlap((x0, y0, x1, y1))
                if raw_ov < best_score:
                    best_score = raw_ov
                    best_anchor = (ax, ay)

        # Fallback sweep across the printable interior to find a collision-free slot
        step_x = max(8.0, min(20.0, w * 0.5))
        step_y = max(5.0, min(12.0, h * 0.7))
        ay = self.max_y
        while ay >= self.min_y + h - 1e-6:
            ax = self.min_x
            while ax <= self.max_x - w + 1e-6:
                x0, y0, x1, y1 = ax, ay - h, ax + w, ay
                padded = (x0 - pad_mm, y0 - pad_mm, x1 + pad_mm, y1 + pad_mm)
                if self._total_overlap(padded) <= 1e-6:
                    self.reserve(padded)
                    return (ax, ay)
                raw_ov = self._total_overlap((x0, y0, x1, y1))
                if raw_ov < best_score:
                    best_score = raw_ov
                    best_anchor = (ax, ay)
                ax += step_x
            ay -= step_y

        if best_anchor is None:
            vx0, vy0, vx1, vy1 = view_rect_mm
            best_anchor = self._clamp_anchor((vx0 + vx1 - w) / 2.0, vy1 + gap_mm + h, w, h)
        else:
            best_anchor = self._clamp_anchor(best_anchor[0], best_anchor[1], w, h)
        ax, ay = best_anchor
        self.reserve((ax - pad_mm, ay - h - pad_mm, ax + w + pad_mm, ay + pad_mm))
        return (ax, ay)


def _build_assoc_dim_reserved_rects(
    resolved_view_rects: Dict[str, Tuple[float, float, float, float]],
    assoc_dim_count: int,
) -> List[Tuple[float, float, float, float]]:
    """Build exclusion strips around views that host live associative dimensions."""
    if assoc_dim_count <= 0:
        return []
    strips: List[Tuple[float, float, float, float]] = []
    front_rect = resolved_view_rects.get("front")
    if front_rect is not None:
        vx0, vy0, vx1, vy1 = front_rect
        # Bottom horizontal envelope dim & witness lines (e.g. X width)
        strips.append((vx0 - 4.0, vy0 - 22.0, vx1 + 4.0, vy0))
        # Right vertical envelope dim & witness lines (e.g. Y height)
        strips.append((vx1, vy0 - 4.0, vx1 + 22.0, vy1 + 4.0))
    for vk in ("right", "section_aa", "top"):
        sec_rect = resolved_view_rects.get(vk)
        if sec_rect is not None:
            rx0, ry0, rx1, ry1 = sec_rect
            strips.append((rx0 - 2.0, ry0 - 10.0, rx1 + 2.0, ry0))
            strips.append((rx1, ry0 - 2.0, rx1 + 10.0, ry1 + 2.0))
    return strips


def _should_skip_redundant_assoc_callout(
    item: DrawingDimensionItem,
    assoc_dim_count: int,
    bbox_mm: Tuple[float, float, float],
) -> bool:
    """Return True when a fallback front X/Y envelope note duplicates live associative dims."""
    if assoc_dim_count < 2:
        return False
    note_stripped = (item.notes or "").strip()
    if note_stripped in ("外形长X", "外形高Y"):
        return True
    if (item.dim_type or "linear").strip().lower() != "linear":
        return False
    if (item.view or "front").strip().lower() != "front":
        return False
    if (item.count_prefix or "").strip() or (item.tolerance or "").strip():
        return False
    if note_stripped not in ("", "外形X", "外形Y"):
        return False
    lbl = (item.label or "").strip()
    if not lbl:
        return False
    dx, dy = float(bbox_mm[0]), float(bbox_mm[1])
    env_labels = {f"{v:g}" for v in (dx, dy) if math.isfinite(v) and v > 0.05}
    return lbl in env_labels


def _lookup_progid_executable(prog_id: str) -> Optional[str]:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{prog_id}\\CLSID") as clsid_key:
            clsid_val, _ = winreg.QueryValueEx(clsid_key, "")
        clsid = str(clsid_val or "").strip()
        if not clsid:
            return None
        with winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT, f"CLSID\\{clsid}\\LocalServer32"
        ) as srv_key:
            srv_val, _ = winreg.QueryValueEx(srv_key, "")
        raw_cmd = os.path.expandvars(str(srv_val or "").strip())
        if not raw_cmd:
            return None
        if raw_cmd.startswith('"'):
            end_q = raw_cmd.find('"', 1)
            exe_path = raw_cmd[1:end_q].strip() if end_q > 1 else raw_cmd.strip('"').strip()
        else:
            exe_match = re.match(r"^(.+?\.exe)(?:\s|$)", raw_cmd, flags=re.IGNORECASE)
            exe_path = exe_match.group(1).strip() if exe_match else raw_cmd
        if exe_path and os.path.isfile(exe_path):
            return exe_path
    except (OSError, TypeError):
        return None
    return None


def _solidworks_install_roots() -> List[str]:
    roots: List[str] = []
    for raw_root in (
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        r"C:\Program Files",
    ):
        if raw_root and raw_root not in roots:
            roots.append(raw_root)
    return roots


def detect_installed_solidworks_versions() -> List[Dict[str, object]]:
    """Detect locally installed SolidWorks 2016–2026 releases sorted descending by year."""
    found: Dict[int, Dict[str, object]] = {}
    for year in SW_SUPPORTED_YEARS:
        major = solidworks_major_from_year(year)
        if major is None:
            continue
        prog_id = f"SldWorks.Application.{major}"
        exe_path = _lookup_progid_executable(prog_id)
        if exe_path:
            found[year] = {
                "year": year,
                "major": major,
                "prog_id": prog_id,
                "exe_path": exe_path,
            }

    for root in _solidworks_install_roots():
        corp_dir = os.path.join(root, "SOLIDWORKS Corp")
        if not os.path.isdir(corp_dir):
            continue
        try:
            subdirs = [
                d
                for d in os.listdir(corp_dir)
                if d.lower().startswith("solidworks")
                and os.path.isdir(os.path.join(corp_dir, d))
            ]
        except OSError:
            continue
        for d in subdirs:
            m = re.search(r"(20\d{2})", d)
            if not m:
                continue
            year = int(m.group(1))
            if year in found or year not in SW_SUPPORTED_YEARS:
                continue
            major = solidworks_major_from_year(year)
            if major is None:
                continue
            candidate = os.path.join(corp_dir, d, "SLDWORKS.exe")
            if os.path.isfile(candidate):
                found[year] = {
                    "year": year,
                    "major": major,
                    "prog_id": f"SldWorks.Application.{major}",
                    "exe_path": candidate,
                }

    return [found[y] for y in sorted(found.keys(), reverse=True)]


def find_sldworks_executable(preferred_version: str = "auto") -> Optional[str]:
    """Locate local SLDWORKS.exe via HKCR CLSID LocalServer32 registry keys, then standard install roots."""
    prog_ids = resolve_sw_prog_ids(preferred_version)
    if winreg is not None:
        for prog_id in prog_ids:
            exe_path = _lookup_progid_executable(prog_id)
            if exe_path:
                return exe_path

    pinned = str(preferred_version or "").strip().lower()
    pinned_year_int: Optional[int] = (
        int(pinned) if (pinned != "auto" and pinned in SW_PREFERRED_VERSIONS) else None
    )

    for root in _solidworks_install_roots():
        corp_dir = os.path.join(root, "SOLIDWORKS Corp")
        if not os.path.isdir(corp_dir):
            continue
        try:
            subdirs = [
                d
                for d in os.listdir(corp_dir)
                if d.lower().startswith("solidworks")
                and os.path.isdir(os.path.join(corp_dir, d))
            ]
        except OSError:
            continue
        if pinned_year_int is not None:
            matched_subdirs: List[str] = []
            for d in subdirs:
                m = re.search(r"(20\d{2})", d)
                if m and int(m.group(1)) == pinned_year_int:
                    matched_subdirs.append(d)
            subdirs = matched_subdirs
            if not subdirs:
                continue
        subdirs.sort(
            key=lambda name: (tuple(int(n) for n in re.findall(r"\d+", name)), name.lower()),
            reverse=True,
        )
        for d in subdirs:
            candidate = os.path.join(corp_dir, d, "SLDWORKS.exe")
            if os.path.isfile(candidate):
                return candidate
    return None


def unwrap(v):
    """Safely unwrap a 0-arg COM getter without invoking CDispatch.__call__."""
    if callable(v) and not hasattr(v, "_oleobj_"):
        return v()
    return v


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", (name or "Part").strip())


class NonPartDrawingError(ValueError):
    """Raised when a non-single-part drawing spec is passed to 3D modeling."""


class CustomScriptExecutionError(RuntimeError):
    """Raised strictly when custom_script 3D execution or zero-mass verification fails
    (distinct from drawing generation or file save/export errors)."""


_ROUGHNESS_GRIND_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?:▽{4,}\s*[Gg](?![A-Za-z])|(?<![A-Za-z])[Gg]\s*▽{4,})"), "磨削Ra0.8"),
    (re.compile(r"(?:▽{3}\s*[Gg](?![A-Za-z])|(?<![A-Za-z])[Gg]\s*▽{3})"), "磨削Ra1.6"),
    (re.compile(r"(?:▽{2}\s*[Gg](?![A-Za-z])|(?<![A-Za-z])[Gg]\s*▽{2})"), "磨削Ra6.3"),
    (re.compile(r"(?:▽\s*[Gg](?![A-Za-z])|(?<![A-Za-z])[Gg]\s*▽)"), "磨削Ra12.5"),
)

_ROUGHNESS_PLAIN_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"▽{4,}"), "Ra0.8"),
    (re.compile(r"▽{3}"), "Ra1.6"),
    (re.compile(r"▽{2}"), "Ra6.3"),
    (re.compile(r"▽"), "Ra12.5"),
)

_SW_FONT_UNSAFE_REPLACEMENTS: Tuple[Tuple[str, str], ...] = (
    ("\u00b3", "^3"),   # ³
    ("\u00b2", "^2"),   # ²
    ("\u2248", "约"),   # ≈
    ("\u2013", "-"),    # –
    ("\u2014", "-"),    # —
    ("\u00d8", "Φ"),    # Ø (missing in HYSWLongFangSong.ttf)
    ("\u2205", "Φ"),    # ∅
    ("\u2300", "Φ"),    # ⌀
    ("\u2022", "."),    # •
)

_TRAD_TO_SIMP_MAP: Dict[str, str] = {
    "側": "侧", "軸": "轴", "線": "线", "擋": "挡", "連": "连", "鉆": "钻", "鑽": "钻", "調": "调", "質": "质", "滲": "渗",
    "強": "强", "絲": "丝", "標": "标", "為": "为", "週": "周", "後": "后", "頭": "头", "齒": "齿", "輪": "轮", "盤": "盘",
    "塊": "块", "壓": "压", "夾": "夹", "桿": "杆", "撐": "撑", "彈": "弹", "鎖": "锁", "緊": "紧", "銷": "销", "襯": "衬",
    "導": "导", "墊": "垫", "圓": "圆", "徑": "径", "寬": "宽", "長": "长", "數": "数", "圖": "图", "號": "号", "備": "备",
    "註": "注", "機": "机", "構": "构", "車": "车", "鐵": "铁", "鋼": "钢", "銅": "铜", "鋁": "铝", "鑄": "铸", "鍛": "锻",
    "熱": "热", "處": "处", "銑": "铣", "鏜": "镗", "鉸": "铰", "衝": "冲", "沖": "冲", "擊": "击", "離": "离", "煞": "刹",
    "搖": "摇", "雙": "双", "單": "单", "對": "对", "邊": "边", "進": "进", "過": "过", "與": "与", "無": "无", "應": "应",
    "須": "须", "計": "计", "設": "设", "審": "审", "製": "制", "廠": "厂", "業": "业", "實": "实", "體": "体", "點": "点",
    "區": "区", "組": "组", "裝": "装", "運": "运", "轉": "转", "動": "动", "傳": "传", "開": "开", "關": "关", "門": "门",
    "蓋": "盖", "條": "条", "準": "准", "規": "规", "範": "范", "驗": "验", "檢": "检", "試": "试", "產": "产", "當": "当",
    "從": "从", "變": "变", "換": "换", "減": "减", "總": "总", "結": "结", "級": "级", "細": "细", "縫": "缝", "紋": "纹",
    "維": "维", "護": "护", "補": "补", "電": "电", "氣": "气", "溝": "沟", "彎": "弯", "斷": "断", "節": "节", "輕": "轻",
    "載": "载", "較": "较", "軟": "软", "韌": "韧", "餘": "余", "個": "个", "這": "这", "時": "时", "間": "间", "內": "内",
    "兩": "两", "幾": "几", "專": "专", "簽": "签", "頁": "页", "張": "张", "紙": "纸", "顏": "颜", "題": "题", "類": "类",
    "顯": "显", "飛": "飞", "馬": "马", "驅": "驱", "齊": "齐", "黃": "黄", "歸": "归", "確": "确", "認": "认", "說": "说",
    "請": "请", "讀": "读", "讓": "让", "許": "许", "訂": "订", "詳": "详", "語": "语", "證": "证", "識": "识", "議": "议",
    "負": "负", "責": "责", "貨": "货", "資": "资", "約": "约", "紀": "纪", "純": "纯", "紛": "纷", "紡": "纺", "終": "终",
    "絕": "绝", "絞": "绞", "統": "统", "綁": "绑", "經": "经", "綜": "综", "綠": "绿", "綱": "纲", "網": "网", "練": "练",
    "編": "编", "緩": "缓", "緣": "缘", "縮": "缩", "縱": "纵", "績": "绩", "織": "织", "繞": "绕", "繪": "绘", "繼": "继",
    "續": "续", "纏": "缠", "擺": "摆", "擴": "扩", "掃": "扫", "掛": "挂", "損": "损", "搶": "抢", "擇": "择", "據": "据",
    "擠": "挤", "擰": "拧", "儲": "储", "傷": "伤", "傾": "倾", "僅": "仅", "價": "价", "儀": "仪", "優": "优", "嚴": "严",
    "圍": "围", "團": "团", "堅": "坚", "墜": "坠", "壞": "坏", "夠": "够", "奪": "夺", "獎": "奖", "奮": "奋", "學": "学",
    "寧": "宁", "寫": "写", "寶": "宝", "尋": "寻", "層": "层", "屬": "属", "師": "师", "帶": "带", "幫": "帮", "廣": "广",
    "庫": "库", "廢": "废", "廳": "厅", "異": "异", "棄": "弃", "錄": "录", "徹": "彻", "復": "复", "徵": "征", "憶": "忆",
    "懸": "悬", "懷": "怀", "態": "态", "慣": "惯", "戰": "战", "揚": "扬", "舊": "旧", "暫": "暂", "曆": "历", "書": "书",
    "會": "会", "東": "东", "極": "极", "樣": "样", "橫": "横", "橋": "桥", "檔": "档", "欄": "栏", "權": "权", "溫": "温",
    "測": "测", "滿": "满", "濾": "滤", "滾": "滚", "漢": "汉", "潤": "润", "漲": "涨", "潔": "洁", "潛": "潜", "濃": "浓",
    "濕": "湿", "燒": "烧", "煉": "炼", "煙": "烟", "爐": "炉", "獨": "独", "現": "现", "環": "环", "畢": "毕", "畫": "画",
    "發": "发", "皺": "皱", "盡": "尽", "監": "监", "眾": "众", "碼": "码", "礦": "矿", "磚": "砖", "礎": "础", "礙": "碍",
    "稱": "称", "種": "种", "積": "积", "穩": "稳", "窮": "穷", "競": "竞", "筆": "笔", "簡": "简", "築": "筑", "篩": "筛",
    "籌": "筹", "籃": "篮", "糧": "粮", "聯": "联", "聲": "声", "職": "职", "聽": "听", "脫": "脱", "脹": "胀", "腦": "脑",
    "腫": "肿", "腳": "脚", "膠": "胶", "臨": "临", "舉": "举", "艙": "舱", "萬": "万", "葉": "叶", "著": "着", "藍": "蓝",
    "藥": "药", "虧": "亏", "蝕": "蚀", "術": "术", "衛": "卫", "裡": "里", "裏": "里", "複": "复", "見": "见", "視": "视",
    "覽": "览", "覺": "觉", "觀": "观", "觸": "触", "討": "讨", "訓": "训", "訊": "讯", "記": "记", "講": "讲", "論": "论",
    "訪": "访", "評": "评", "話": "话", "該": "该", "誤": "误", "諸": "诸", "課": "课", "誰": "谁", "談": "谈", "謀": "谋",
    "謝": "谢", "譜": "谱", "譯": "译", "豐": "丰", "豎": "竖", "財": "财", "貢": "贡", "貧": "贫", "販": "贩", "貫": "贯",
    "費": "费", "貼": "贴", "貴": "贵", "買": "买", "貸": "贷", "貿": "贸", "賀": "贺", "賦": "赋", "賞": "赏", "賠": "赔",
    "賴": "赖", "賺": "赚", "賽": "赛", "贈": "赠", "贊": "赞", "贏": "赢", "趨": "趋", "躍": "跃", "軌": "轨", "軍": "军",
    "軒": "轩", "輔": "辅", "輛": "辆", "輝": "辉", "輥": "辊", "輩": "辈", "輯": "辑", "輸": "输", "輻": "辐", "轍": "辙",
    "辦": "办", "辭": "辞", "辯": "辩", "達": "达", "遷": "迁", "選": "选", "遺": "遗", "邁": "迈", "還": "还", "遠": "远",
    "違": "违", "遲": "迟", "適": "适", "遙": "遥", "遞": "递", "邏": "逻", "郵": "邮", "鄰": "邻", "採": "采", "釋": "释",
    "針": "针", "釘": "钉", "鈣": "钙", "鈦": "钛", "鈍": "钝", "鈉": "钠", "鈑": "钣", "鈞": "钧", "鉛": "铅", "鉤": "钩",
    "鈕": "钮", "鈴": "铃", "鈾": "铀", "銘": "铭", "鉻": "铬", "銀": "银", "鋪": "铺", "鏈": "链", "鋤": "锄", "鍋": "锅",
    "鋅": "锌", "銳": "锐", "錯": "错", "錨": "锚", "錫": "锡", "錐": "锥", "錦": "锦", "錠": "锭", "鍵": "键", "鋸": "锯",
    "錳": "锰", "鍍": "镀", "鎂": "镁", "鎮": "镇", "鎳": "镍", "鎢": "钨", "鏡": "镜", "鐘": "钟", "鑑": "鉴", "鑒": "鉴",
    "閃": "闪", "閉": "闭", "問": "问", "閒": "闲", "悶": "闷", "閘": "闸", "鬧": "闹", "聞": "闻", "閥": "阀", "閣": "阁",
    "閱": "阅", "闊": "阔", "闡": "阐", "陣": "阵", "陰": "阴", "陳": "陈", "陸": "陆", "陽": "阳", "階": "阶", "際": "际",
    "隨": "随", "險": "险", "隱": "隐", "難": "难", "雜": "杂", "霧": "雾", "靜": "静", "韋": "韦", "韓": "韩", "響": "响",
    "頂": "顶", "項": "项", "順": "顺", "預": "预", "頑": "顽", "頒": "颁", "頓": "顿", "頗": "颇", "領": "领", "頻": "频",
    "顆": "颗", "額": "额", "願": "愿", "顧": "顾", "飄": "飘", "飾": "饰", "飽": "饱", "養": "养", "館": "馆", "馳": "驰",
    "駁": "驳", "駐": "驻", "駕": "驾", "駛": "驶", "駝": "驼", "驚": "惊", "驟": "骤", "鬆": "松", "魚": "鱼", "魯": "鲁",
    "鮮": "鲜", "鳥": "鸟", "鳴": "鸣", "鹽": "盐", "麥": "麦", "麵": "面", "黨": "党", "齡": "龄", "龍": "龙", "龐": "庞",
    "龜": "龟", "託": "托", "佈": "布", "檯": "台", "臺": "台", "並": "并", "於": "于", "劃": "划", "儘": "尽", "摺": "折",
    "疊": "叠", "攔": "拦", "櫃": "柜", "燙": "烫", "牆": "墙", "牽": "牵", "糾": "纠", "紅": "红", "納": "纳", "紳": "绅",
    "紹": "绍", "絡": "络", "給": "给", "綴": "缀", "締": "缔", "緬": "缅", "緯": "纬", "緻": "致", "縛": "缚", "繩": "绳",
    "纖": "纤", "纜": "缆", "羅": "罗", "罷": "罢", "風": "风",
}
_TRAD_TO_SIMP_TABLE = str.maketrans(_TRAD_TO_SIMP_MAP)


def _parse_ttf_cmap_codepoints(ttf_path: str) -> Optional[FrozenSet[int]]:
    """Pure-Python TrueType/OpenType cmap parser returning mapped Unicode codepoints, or None on error."""
    try:
        with open(ttf_path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if len(data) < 12:
        return None
    try:
        sfnt_ver, num_tables = struct.unpack_from(">IH", data, 0)
        if sfnt_ver not in (0x00010000, 0x4F54544F, 0x74727565):
            return None
        cmap_off: Optional[int] = None
        for i in range(num_tables):
            rec_pos = 12 + i * 16
            if rec_pos + 16 > len(data):
                return None
            tag, _cksum, off, _length = struct.unpack_from(">4sIII", data, rec_pos)
            if tag == b"cmap":
                cmap_off = off
                break
        if cmap_off is None or cmap_off + 4 > len(data):
            return None
        _ver, num_subtables = struct.unpack_from(">HH", data, cmap_off)
        candidates: List[Tuple[int, int, int]] = []
        for i in range(num_subtables):
            sub_rec = cmap_off + 4 + i * 8
            if sub_rec + 8 > len(data):
                break
            pid, eid, rel_off = struct.unpack_from(">HHI", data, sub_rec)
            abs_off = cmap_off + rel_off
            if abs_off + 2 > len(data):
                continue
            fmt = struct.unpack_from(">H", data, abs_off)[0]
            if (pid, eid, fmt) == (3, 10, 12):
                rank = 0
            elif (pid, eid, fmt) == (3, 1, 4):
                rank = 1
            elif pid == 0 and fmt == 12:
                rank = 2
            elif pid == 0 and fmt == 4:
                rank = 3
            else:
                continue
            candidates.append((rank, fmt, abs_off))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        _rank, fmt, abs_off = candidates[0]

        codepoints: set[int] = set()
        if fmt == 12:
            if abs_off + 16 > len(data):
                return None
            _f, _res, sub_len, _lang, num_groups = struct.unpack_from(">HHIII", data, abs_off)
            sub_end = min(len(data), abs_off + sub_len) if sub_len >= 16 else len(data)
            for i in range(num_groups):
                g_pos = abs_off + 16 + i * 12
                if g_pos + 12 > sub_end:
                    break
                start_c, end_c, start_gid = struct.unpack_from(">III", data, g_pos)
                clamped_end = min(end_c, 0x10FFFF)
                if start_c > clamped_end:
                    continue
                for cp in range(start_c, clamped_end + 1):
                    if start_gid + (cp - start_c) != 0:
                        codepoints.add(cp)
        elif fmt == 4:
            if abs_off + 14 > len(data):
                return None
            _f, sub_len, _lang, seg_count_x2 = struct.unpack_from(">HHHH", data, abs_off)
            if seg_count_x2 < 2 or seg_count_x2 % 2 != 0:
                return None
            seg_count = seg_count_x2 // 2
            end_codes_off = abs_off + 14
            start_codes_off = end_codes_off + seg_count * 2 + 2
            id_delta_off = start_codes_off + seg_count * 2
            id_range_off = id_delta_off + seg_count * 2
            min_sub_len = (id_range_off + seg_count * 2) - abs_off
            if abs_off + min_sub_len > len(data):
                return None
            sub_end = min(len(data), abs_off + sub_len) if sub_len >= min_sub_len else len(data)
            for i in range(seg_count):
                end_c = struct.unpack_from(">H", data, end_codes_off + i * 2)[0]
                start_c = struct.unpack_from(">H", data, start_codes_off + i * 2)[0]
                id_delta = struct.unpack_from(">h", data, id_delta_off + i * 2)[0]
                ro_pos = id_range_off + i * 2
                id_ro = struct.unpack_from(">H", data, ro_pos)[0]
                if (start_c == 0xFFFF and end_c == 0xFFFF) or start_c > end_c:
                    continue
                for cp in range(start_c, end_c + 1):
                    if id_ro == 0:
                        gid = (cp + id_delta) & 0xFFFF
                    else:
                        g_pos = ro_pos + id_ro + (cp - start_c) * 2
                        if g_pos + 2 > sub_end:
                            continue
                        gid = struct.unpack_from(">H", data, g_pos)[0]
                        if gid != 0:
                            gid = (gid + id_delta) & 0xFFFF
                    if gid != 0:
                        codepoints.add(cp)
        return frozenset(codepoints) if codepoints else None
    except (struct.error, ValueError, TypeError):
        return None


@functools.lru_cache(maxsize=1)
def _load_sw_drawing_font_codepoints() -> Optional[FrozenSet[int]]:
    """Load mapped codepoints from Windows HYSWLongFangSong.ttf, or None when absent/unreadable."""
    fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    target_path: Optional[str] = None
    try:
        for entry in os.listdir(fonts_dir):
            if entry.lower() == "hyswlongfangsong.ttf":
                target_path = os.path.join(fonts_dir, entry)
                break
    except OSError:
        target_path = None
    if target_path is None:
        fallback = r"C:\Windows\Fonts\hyswlongfangsong.ttf"
        if os.path.isfile(fallback):
            target_path = fallback
    if target_path is None:
        return None
    return _parse_ttf_cmap_codepoints(target_path)


def _filter_sw_font_safe_chars(text: str) -> str:
    """Filter characters to glyphs supported by HYSWLongFangSong.ttf (or ASCII+GB2312 fallback)."""
    font_cps = _load_sw_drawing_font_codepoints()
    out: List[str] = []
    if font_cps is not None:
        for ch in text:
            if ch in ("\n", "\r", "\t", " "):
                out.append(ch)
                continue
            cp = ord(ch)
            if cp in font_cps:
                out.append(ch)
            elif 0xFF01 <= cp <= 0xFF5E and (cp - 0xFEE0) in font_cps:
                out.append(chr(cp - 0xFEE0))
    else:
        for ch in text:
            if ch in ("\n", "\r", "\t", " "):
                out.append(ch)
                continue
            cp = ord(ch)
            if 0x20 <= cp <= 0x7E:
                out.append(ch)
                continue
            try:
                ch.encode("gb2312")
                out.append(ch)
                continue
            except UnicodeEncodeError:
                pass
            if 0xFF01 <= cp <= 0xFF5E:
                out.append(chr(cp - 0xFEE0))
    return "".join(out)

_SW_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CHAMFER_OR_DEBURR_RE = re.compile(r"去锐角|倒角|(?<![A-Za-z0-9])C\d+(?:\.\d+)?", re.IGNORECASE)
_TOL_BAND_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"(?<!\d)0\s*[~～\-]\s*6(?!\d)"),
    re.compile(r"(?<!\d)6\s*[~～\-]\s*30(?!\d)"),
    re.compile(r"(?<!\d)30\s*[~～\-]\s*(?:100|120)(?!\d)"),
    re.compile(r"(?<!\d)(?:100|120)\s*[~～\-]\s*(?:300|400)(?!\d)"),
)
_TOL_CENTER_DIST_RE = re.compile(
    r"(?:孔中心距|中心距|孔距)[^，。；;\n]{0,16}?((?:±|\+/-)\s*\d+(?:\.\d+)?)"
)


_TRACKED_SOLID_FEATURE_TYPES: FrozenSet[str] = frozenset({
    "Extrusion",
    "Revolution",
    "ICE",
    "Fillet",
    "Chamfer",
    "CosmeticThread",
    "CutRevolution",
    "RevCut",
    "Sweep",
    "SweptCut",
    "Loft",
    "LoftCut",
    "HoleWzd",
})


def _condense_tolerance_table_line(text: str) -> str:
    """Condense verbose >95-char multi-band general tolerance table dumps into a single crisp GB note."""
    if len(text) <= 95:
        return text
    band_hits = sum(1 for pat in _TOL_BAND_PATTERNS if pat.search(text))
    if band_hits < 2:
        return text
    m_num = re.match(r"^(\s*\d+\s*[\.、]\s*)", text)
    prefix = m_num.group(1) if m_num else ""
    m_cd = _TOL_CENTER_DIST_RE.search(text)
    if m_cd:
        cd_val = re.sub(r"\s+", "", m_cd.group(1)).replace("+/-", "±")
        return f"{prefix}未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)，孔中心距{cd_val}"
    if "中心距" in text or "孔距" in text or "0.25" in text:
        return f"{prefix}未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)，孔中心距±0.25"
    return f"{prefix}未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)"


def _replace_triangle_roughness(text: str) -> str:
    """Convert JIS/Taiwan triangle roughness tokens (▽..▽▽▽▽, with optional G grind) to GB/T Ra notation."""
    s = str(text or "")
    for pat, repl in _ROUGHNESS_GRIND_RULES:
        s = pat.sub(repl, s)
    for pat, repl in _ROUGHNESS_PLAIN_RULES:
        s = pat.sub(repl, s)
    s = s.replace("\u25b3", "").replace("\u25bd", "")  # strip stray △ / ▽
    return s


def normalize_roughness_to_gb(text: str) -> str:
    """Normalize surface roughness text to GB/T Ra notation safe for SolidWorks HYSWLongFangSong font."""
    s = sanitize_sw_note_text(text)
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"[ \t\r\n]+", " ", s).strip()
    if not s or not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", s):
        return "Ra12.5"
    return s


def sanitize_sw_note_text(text: str) -> str:
    """Sanitize any SolidWorks drawing note or custom-property text against HYSWLongFangSong-unsafe symbols."""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _replace_triangle_roughness(s)
    for bad, good in _SW_FONT_UNSAFE_REPLACEMENTS:
        s = s.replace(bad, good)
    s = _SW_CTRL_CHARS_RE.sub("", s)
    s = s.translate(_TRAD_TO_SIMP_TABLE)
    s = _filter_sw_font_safe_chars(s)
    return s


def _visual_char_cols(ch: str) -> float:
    """Return approximate CJK column width (wide/CJK=1.0, ASCII/narrow=0.55)."""
    eaw = unicodedata.east_asian_width(ch)
    return 1.0 if eaw in ("W", "F") else 0.55


def _visual_str_cols(text: str) -> float:
    return sum(_visual_char_cols(ch) for ch in text)


def format_drawing_tech_notes_lines(spec: BlueprintSpec) -> Tuple[List[str], List[str]]:
    """Clean, condense, deduplicate, and sequentially number drawing technical notes."""
    safe_roughness = normalize_roughness_to_gb(spec.default_roughness)
    sanitized_user_notes: List[str] = []
    seen_keys: Set[str] = set()
    if spec.technical_notes:
        for line in spec.technical_notes:
            raw = re.sub(r"^\d+[\.、\s]+", "", str(line or "").strip())
            clean = _condense_tolerance_table_line(sanitize_sw_note_text(raw)).strip()
            if not clean:
                continue
            dedup_key = re.sub(r"\s+", " ", clean).strip()
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            sanitized_user_notes.append(clean)

    tech_lines = ["技术要求："]
    if sanitized_user_notes:
        for idx, clean in enumerate(sanitized_user_notes, start=1):
            tech_lines.append(f"{idx}. {clean}")
    else:
        tech_lines.append(f"1. 材料：{sanitize_sw_note_text(spec.material)}；")
        if spec.heat_treatment:
            tech_lines.append(f"2. {sanitize_sw_note_text(spec.heat_treatment)}；")
        tech_lines.append(f"3. 其余表面粗糙度 {safe_roughness}，锐边倒钝；未注公差按 GB/T 1804-m。")
    return tech_lines, sanitized_user_notes


def wrap_tech_notes_lines(
    lines: List[str],
    max_cjk_cols: int = 26,
    max_total_lines: int = 12,
) -> List[str]:
    """Wrap numbered technical-note lines by visual CJK column width with hanging indent
    and cap total height so notes never overflow into the GB title block or sheet border."""
    budget = max(8.0, float(max_cjk_cols))
    indent = "   "
    indent_cols = _visual_str_cols(indent)
    cont_budget = max(4.0, budget - indent_cols)

    wrapped: List[str] = []
    for raw_line in lines:
        for sub_line in str(raw_line or "").replace("\r\n", "\n").split("\n"):
            text = _condense_tolerance_table_line(sub_line.rstrip())
            if not text.strip():
                continue
            if _visual_str_cols(text) <= budget:
                wrapped.append(text)
                continue

            remaining = text
            first_seg = True
            while remaining:
                cur_budget = budget if first_seg else cont_budget
                if _visual_str_cols(remaining) <= cur_budget:
                    wrapped.append(remaining if first_seg else f"{indent}{remaining}")
                    break

                # Advance index until visual width exceeds cur_budget
                cols = 0.0
                cut = 0
                for idx, ch in enumerate(remaining):
                    cw = _visual_char_cols(ch)
                    if cols + cw > cur_budget and idx > 0:
                        break
                    cols += cw
                    cut = idx + 1
                if cut <= 0:
                    cut = 1

                # Prefer breaking at a clean boundary (CJK char, space, or punctuation) if nearby
                best_cut = cut
                if cut < len(remaining) and remaining[cut - 1].isascii() and remaining[cut - 1].isalnum() and remaining[cut].isascii() and remaining[cut].isalnum():
                    scan_start = max(1, cut - 10)
                    for probe in range(cut - 1, scan_start - 1, -1):
                        prev_ch = remaining[probe - 1]
                        if (not prev_ch.isascii()) or prev_ch in " ,.;:/，。；：、)-]":
                            best_cut = probe
                            break

                piece = remaining[:best_cut].rstrip()
                if not piece:
                    piece = remaining[:cut]
                    best_cut = cut
                wrapped.append(piece if first_seg else f"{indent}{piece}")
                remaining = remaining[best_cut:].lstrip()
                first_seg = False

    if max_total_lines > 0 and len(wrapped) > max_total_lines:
        if max_total_lines == 1:
            return wrapped[:1]
        return wrapped[: max_total_lines - 1] + [f"{indent}...(其余详见原图)"]
    return wrapped


def parse_scale(scale_str: str) -> Tuple[float, float]:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*$", str(scale_str or "1:1"))
    if m:
        num, den = float(m.group(1)), float(m.group(2))
        if num > 0 and den > 0:
            return num, den
    return 1.0, 1.0


def _snapshot_file_state(path: str) -> Tuple[bool, int, int]:
    """Return (exists_regular_file, mtime_ns, size) for path, or (False, 0, 0)."""
    if not path:
        return False, 0, 0
    try:
        st = os.stat(path)
    except OSError:
        return False, 0, 0
    if not stat.S_ISREG(st.st_mode):
        return False, 0, 0
    return True, int(st.st_mtime_ns), int(st.st_size)


def _is_fresh_valid_saved_file(path: str, prev_state: Tuple[bool, int, int]) -> bool:
    """Return True if path is a freshly written non-empty regular file (with %PDF- header and
    PyMuPDF non-truncated content validation for PDFs > 4096 bytes)."""
    exists, new_mtime_ns, new_size = _snapshot_file_state(path)
    if not exists or new_size <= 0:
        return False
    prev_exists, prev_mtime_ns, prev_size = prev_state
    if prev_exists and new_mtime_ns == prev_mtime_ns and new_size == prev_size:
        return False
    if str(path).lower().endswith(".pdf"):
        try:
            with open(path, "rb") as fh:
                header = fh.read(5)
        except OSError:
            return False
        if header != b"%PDF-":
            return False
        if new_size > 4096:
            pymupdf_mod = None
            try:
                import pymupdf as pymupdf_mod
            except ImportError:
                try:
                    import fitz as pymupdf_mod
                except ImportError:
                    pymupdf_mod = None
            if pymupdf_mod is not None:
                pdf_doc = None
                try:
                    pdf_doc = pymupdf_mod.open(path)
                    if len(pdf_doc) < 1:
                        return False
                    page = pdf_doc[0]
                    n_drawings = len(page.get_drawings())
                    n_text_lines = len(page.get_text("text").splitlines())
                    if n_drawings < 10 and n_text_lines < 25:
                        return False
                except Exception:
                    return False
                finally:
                    if pdf_doc is not None:
                        try:
                            pdf_doc.close()
                        except Exception:
                            pass
    return True


def _render_pdf_preview_png(pdf_path: str, dst_png_path: str, max_side: int = 2200) -> bool:
    """Render page 0 of a vector PDF to a crisp PNG atomically via PyMuPDF.

    Returns True iff `dst_png_path` exists and is non-empty; returns False cleanly on any failure.
    """
    if not pdf_path or not dst_png_path or not os.path.isfile(pdf_path):
        return False
    try:
        import pymupdf
    except ImportError as exc:
        logger.debug("pymupdf unavailable for PDF preview rendering (%s): %s", pdf_path, exc)
        return False

    doc = None
    tmp_path: Optional[str] = None
    try:
        doc = pymupdf.open(pdf_path)
        if len(doc) == 0:
            logger.debug("PDF has no pages for preview rendering: %s", pdf_path)
            return False
        page = doc[0]
        rect = page.rect
        scale = min(4.0, max(1.5, float(max_side) / max(float(rect.width), float(rect.height), 1.0)))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)

        dst_p = Path(dst_png_path)
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=str(dst_p.parent),
            prefix=f".{dst_p.stem}_",
            suffix=".tmp.png",
            delete=False,
        ) as tf:
            tmp_path = tf.name
        pix.save(tmp_path)
        if not (os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0):
            logger.debug("PDF preview render produced empty temp PNG for %s", pdf_path)
            return False
        os.replace(tmp_path, dst_png_path)
        tmp_path = None
        return os.path.isfile(dst_png_path) and os.path.getsize(dst_png_path) > 0
    except Exception as exc:
        logger.debug("PDF preview rendering failed for %s: %s", pdf_path, exc)
        return False
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception as close_exc:
                logger.debug("Failed to close PDF document %s: %s", pdf_path, close_exc)
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


_FORBIDDEN_CALL_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "input",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
    }
)


_FORBIDDEN_REF_NAMES = frozenset({"win32com", "pythoncom"})


def _validate_custom_script_ast(code: str) -> None:
    """Validate AI-generated SolidWorks custom script AST against unsafe imports/calls/dunders.

    Note: `sw` and `doc` remain trusted SolidWorks COM proxies; this check guards against
    Python/COM module escapes rather than arbitrary SolidWorks API calls.
    """
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "math":
                    raise ValueError(f"自定义脚本禁止导入模块: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module != "math":
                raise ValueError(f"自定义脚本禁止从模块导入: {node.module or '.'}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                raise ValueError(f"自定义脚本禁止访问双下划线属性: {node.attr}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id.endswith("__"):
                raise ValueError(f"自定义脚本禁止访问双下划线标识符: {node.id}")
            if node.id in _FORBIDDEN_REF_NAMES:
                raise ValueError(f"自定义脚本禁止直接引用模块: {node.id}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALL_NAMES:
                raise ValueError(f"自定义脚本禁止调用危险函数: {node.func.id}")


@dataclass
class BuildOutput:
    part_path: str
    drawing_path: str
    pdf_path: str
    preview_3d_path: str
    preview_drw_path: str
    calculated_mass_kg: float
    features: List[str]
    log_lines: List[str]
    step_path: str = ""
    dwg_path: str = ""
    preview_3d_back_path: str = ""
    failed_boss_count: int = 0
    failed_cut_count: int = 0
    failed_feature_details: List[str] = field(default_factory=list)
    unconsumed_sketch_count: int = 0
    drawing_only: bool = False
    updated_spec_json: str = ""
    patched_incremental: bool = False


class SolidWorksEngine:
    """Single-threaded STA SolidWorks COM controller."""

    _input_dim_lock = threading.Lock()
    _input_dim_refcount: int = 0
    _input_dim_saved_pref: Optional[bool] = None

    def __init__(self, cfg: AppConfig, manage_com: bool = True):
        self.cfg = cfg
        self._manage_com = bool(manage_com)
        self.sw = None
        self._empty = None
        self.connected_version: str = ""
        self.connected_year: Optional[int] = None
        self.connected_pid: Optional[int] = None
        self._owns_sw_process: bool = False
        self._isolated_spawn: bool = False
        self._spawned_proc: Optional[subprocess.Popen] = None
        self._coinitialized: bool = False
        self._active_logs: List[str] = []
        self._failed_boss_count: int = 0
        self._failed_cut_count: int = 0
        self._failed_feature_details: List[str] = []
        self._in_build: bool = False
        self._active_assoc_dim_count: int = 0

    @property
    def is_headless(self) -> bool:
        return bool(self.cfg.sw_headless_mode)

    @staticmethod
    def _try_set_com_attr(obj, attr: str, value) -> bool:
        try:
            setattr(obj, attr, value)
            return True
        except Exception as exc:
            logger.debug("Optional SolidWorks COM attribute %s=%r skipped: %s", attr, value, exc)
            return False

    @staticmethod
    def _is_sw_alive(app) -> bool:
        if app is None:
            return False
        try:
            _ = unwrap(app.RevisionNumber)
            return True
        except Exception:
            return False

    @staticmethod
    def _try_exit_app(app) -> None:
        if app is None:
            return
        try:
            app.ExitApp()
        except Exception as exc:
            logger.debug("ExitApp cleanup skipped: %s", exc)

    @staticmethod
    def _terminate_spawned_proc(
        proc: Optional[subprocess.Popen], grace_s: float = 5.0
    ) -> None:
        """Cleanly wait/terminate/kill only this engine's own spawned Popen handle."""
        if proc is None:
            return
        try:
            if proc.poll() is None and grace_s > 0:
                try:
                    proc.wait(timeout=grace_s)
                except subprocess.TimeoutExpired:
                    pass
                if proc.poll() is not None:
                    return
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
        except Exception as exc:
            logger.debug("Spawned SolidWorks process cleanup skipped: %s", exc)

    @classmethod
    def _bind_rot_moniker_for_pid(cls, pid: int) -> Tuple[Optional[object], bool]:
        """Look up SolidWorks ROT moniker strictly for `pid`, preferring LaunchComplete."""
        _require_sw_com()
        rot = None
        ctx = None
        enum = None
        complete_name = f"solidworks_launchcomplete_pid_{pid}"
        early_name = f"solidworks_pid_{pid}"
        early_moniker = None

        def _bind(moniker) -> Optional[object]:
            try:
                unk = rot.GetObject(moniker)
                if unk is None:
                    return None
                try:
                    disp = unk.QueryInterface(pythoncom.IID_IDispatch)
                    return win32com.client.Dispatch(disp)
                except (AttributeError, TypeError):
                    return win32com.client.Dispatch(unk)
            except Exception as exc:
                logger.debug("ROT moniker bind for PID=%d failed: %s", pid, exc)
                return None

        try:
            rot = pythoncom.GetRunningObjectTable()
            ctx = pythoncom.CreateBindCtx(0)
            enum = rot.EnumRunning()
            while True:
                ms = enum.Next(1)
                if not ms:
                    break
                moniker = ms[0]
                try:
                    raw_name = str(moniker.GetDisplayName(ctx, None) or "")
                except Exception:
                    continue
                norm = raw_name.strip().lstrip("!").lower()
                if norm == complete_name:
                    app = _bind(moniker)
                    if app is not None:
                        return app, True
                elif norm == early_name and early_moniker is None:
                    early_moniker = moniker
            if early_moniker is not None:
                app = _bind(early_moniker)
                if app is not None:
                    return app, False
            return None, False
        finally:
            enum = None
            ctx = None
            rot = None

    def _attach_rot_by_pid(
        self,
        pid: int,
        *,
        timeout_s: float = 60.0,
        cancel_event: Optional[threading.Event] = None,
        proc: Optional[subprocess.Popen] = None,
    ) -> Optional[object]:
        """Poll ROT until the newly spawned SolidWorks `pid` registers and completes startup."""
        deadline = time.monotonic() + max(1.0, float(timeout_s))

        def _sleep_poll(interval: float = 0.25) -> None:
            if cancel_event is not None:
                cancel_event.wait(interval)
            else:
                time.sleep(interval)

        app = None
        launch_complete = False
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if proc is not None and proc.poll() is not None:
                return None
            try:
                cand, is_complete = self._bind_rot_moniker_for_pid(pid)
            except Exception as exc:
                logger.debug("ROT poll for PID=%d failed: %s", pid, exc)
                cand, is_complete = None, False
            if cand is not None:
                actual_pid = self._try_get_process_id(cand)
                if actual_pid is not None and actual_pid != pid:
                    logger.debug(
                        "Ignoring ROT object with mismatched PID=%s (expected %d)",
                        actual_pid,
                        pid,
                    )
                else:
                    app = cand
                    launch_complete = is_complete
                    break
            _sleep_poll(0.25)

        if app is None:
            return None

        if not launch_complete:
            ready = False
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                if proc is not None and proc.poll() is not None:
                    return None
                try:
                    completed = bool(unwrap(getattr(app, "StartupProcessCompleted", True)))
                    if completed:
                        _ = unwrap(app.RevisionNumber)
                        ready = True
                        break
                except Exception as exc:
                    logger.debug("Waiting for SolidWorks PID=%d startup readiness: %s", pid, exc)
                _sleep_poll(0.25)
            if not ready:
                return None

        if cancel_event is not None and cancel_event.is_set():
            return None
        if proc is not None and proc.poll() is not None:
            return None
        actual_pid = self._try_get_process_id(app)
        if actual_pid is not None and actual_pid != pid:
            logger.debug(
                "Rejecting SolidWorks object with mismatched PID=%s after startup (expected %d)",
                actual_pid,
                pid,
            )
            return None
        return app

    def _spawn_isolated_sw_process(
        self,
        *,
        avoid_pids: Optional[Set[int]] = None,
        timeout_s: float = 60.0,
        cancel_event: Optional[threading.Event] = None,
        keep_minimized_visible: bool = False,
    ) -> Tuple[bool, str]:
        """Launch an isolated `SLDWORKS.exe /r` child process and bind exclusively via its ROT PID moniker."""
        exe_path = find_sldworks_executable(self.cfg.sw_preferred_version)
        if not exe_path:
            return False, "未找到本地 SLDWORKS.exe，无法拉起独立并发实例。"

        popen_kwargs: dict = {"close_fds": True}
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
            popen_kwargs["startupinfo"] = si

        try:
            proc = subprocess.Popen([exe_path, "/r"], **popen_kwargs)
        except OSError as exc:
            return False, f"拉起独立 SLDWORKS.exe 失败: {exc}"

        if avoid_pids and proc.pid in avoid_pids:
            self._terminate_spawned_proc(proc, grace_s=0.0)
            return False, f"新启动进程 PID={proc.pid} 与已有实例冲突。"

        app = self._attach_rot_by_pid(
            proc.pid,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            proc=proc,
        )
        if app is None:
            rc = proc.poll()
            if rc is not None:
                msg = f"独立 SolidWorks 进程 (PID={proc.pid}) 启动后提前退出 (returncode={rc})。"
            elif cancel_event is not None and cancel_event.is_set():
                msg = f"已取消等待独立 SolidWorks 进程 (PID={proc.pid}) 注册。"
            else:
                msg = f"等待独立 SolidWorks 进程 (PID={proc.pid}) 注册 ROT 超时。"
            self._terminate_spawned_proc(proc, grace_s=0.0)
            return False, msg

        pid_verified = False
        try:
            actual_pid = self._try_get_process_id(app)
            if actual_pid is not None and (
                actual_pid != proc.pid or (avoid_pids and actual_pid in avoid_pids)
            ):
                self._terminate_spawned_proc(proc, grace_s=0.0)
                return False, f"独立实例 PID 校验失败 (actual={actual_pid}, expected={proc.pid})。"
            if actual_pid == proc.pid and (not avoid_pids or actual_pid not in avoid_pids):
                pid_verified = True

            ok, msg = self._finalize_connection(
                app,
                owns_process=True,
                minimized_visible=keep_minimized_visible,
            )
            if self.connected_pid is None:
                self.connected_pid = self._try_get_process_id(app)
            if (
                self.connected_pid is None
                or self.connected_pid != proc.pid
                or (avoid_pids and self.connected_pid in avoid_pids)
            ):
                bad_pid = self.connected_pid
                self.sw = None
                self._owns_sw_process = False
                self._isolated_spawn = False
                self.connected_version = ""
                self.connected_year = None
                self.connected_pid = None
                self._spawned_proc = None
                self._terminate_spawned_proc(proc, grace_s=0.0)
                return False, f"独立实例 PID 校验失败 (actual={bad_pid}, expected={proc.pid})。"

            pid_verified = True
            if keep_minimized_visible:
                self._configure_minimized_owned_app(app)
            else:
                self._configure_headless_owned_app(app)
                self._settle_headless_hidden(app, cancel_event=cancel_event)
            self._spawned_proc = proc
            self._isolated_spawn = True
            return ok, msg
        except Exception as exc:
            if pid_verified:
                self._try_exit_app(app)
            self._terminate_spawned_proc(proc, grace_s=3.0)
            self.sw = None
            self._owns_sw_process = False
            self._isolated_spawn = False
            self.connected_version = ""
            self.connected_year = None
            self.connected_pid = None
            self._spawned_proc = None
            return False, f"独立 SolidWorks 实例初始化失败: {exc}"

    @classmethod
    def _configure_minimized_owned_app(cls, app) -> None:
        cls._try_set_com_attr(app, "UserControl", False)
        app.Visible = True
        cls._try_set_com_attr(app, "FrameState", 1)

    @classmethod
    def _configure_headless_owned_app(cls, app) -> None:
        # On SolidWorks 2026, setting FrameState after Visible=False flips Visible back to True.
        cls._try_set_com_attr(app, "FrameState", 1)
        cls._try_set_com_attr(app, "UserControl", False)
        app.Visible = False

    @classmethod
    def _settle_headless_hidden(
        cls,
        app,
        *,
        cancel_event: Optional[threading.Event] = None,
        settle_s: float = 0.8,
        max_wait_s: float = 3.0,
    ) -> None:
        # SolidWorks 2026 may asynchronously flip Visible back to True once ~0.2-0.5s after startup completes.
        start = time.monotonic()
        stable_since: Optional[float] = None
        while time.monotonic() - start < max_wait_s:
            if cancel_event is not None and cancel_event.is_set():
                return
            try:
                vis = bool(unwrap(app.Visible))
            except Exception as exc:
                logger.debug("Optional Visible settle check skipped: %s", exc)
                return
            if vis:
                stable_since = None
                cls._try_set_com_attr(app, "UserControl", False)
                cls._try_set_com_attr(app, "Visible", False)
            else:
                if stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= settle_s:
                    return
            if cancel_event is not None:
                if cancel_event.wait(0.25):
                    return
            else:
                time.sleep(0.25)

    @staticmethod
    def _try_get_process_id(app) -> Optional[int]:
        if app is None:
            return None
        try:
            val = unwrap(app.GetProcessID)
        except Exception as exc:
            logger.debug("GetProcessID unavailable: %s", exc)
            return None
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None

    def _finalize_connection(
        self,
        app,
        owns_process: bool,
        *,
        minimized_visible: bool = False,
    ) -> Tuple[bool, str]:
        ver = str(unwrap(app.RevisionNumber))
        year = solidworks_year_from_revision(ver)
        self.sw = app
        self._owns_sw_process = owns_process
        self.connected_version = ver
        self.connected_year = year
        self.connected_pid = self._try_get_process_id(app)
        base = f"已连接 SolidWorks {year} (v{ver})" if year is not None else f"已连接 SolidWorks {ver}"
        if self.cfg.sw_headless_mode:
            if owns_process and minimized_visible:
                tag = "[后台最小化-独立实例]"
            elif owns_process:
                tag = "[无头模式-独立实例]"
            else:
                tag = "[无头模式-静默文档]"
            return True, f"{base} {tag}"
        return True, base

    def connect(
        self,
        *,
        avoid_pids: Optional[Set[int]] = None,
        cancel_event: Optional[threading.Event] = None,
        spawn_timeout_s: float = 60.0,
        keep_minimized_visible: bool = False,
    ) -> Tuple[bool, str]:
        _require_sw_com()
        if self._manage_com and not self._coinitialized:
            pythoncom.CoInitialize()
            self._coinitialized = True
        self._empty = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)

        pref_ver = str(self.cfg.sw_preferred_version or "").strip().lower()
        pinned_year_int: Optional[int] = (
            int(pref_ver) if (pref_ver != "auto" and pref_ver in SW_PREFERRED_VERSIONS) else None
        )

        # Reuse an already-live COM connection where appropriate to avoid leaking hidden
        # instances or losing ownership of an engine-spawned SW process.
        if self.sw is not None:
            if self._is_sw_alive(self.sw):
                live_year = self.connected_year
                if live_year is None and pinned_year_int is not None:
                    try:
                        live_year = solidworks_year_from_revision(str(unwrap(self.sw.RevisionNumber)))
                    except Exception as exc:
                        logger.debug("Could not read RevisionNumber on live SW check: %s", exc)
                if pinned_year_int is not None and live_year != pinned_year_int:
                    logger.debug(
                        "Live SW year %s does not match pinned version %s; detaching before reconnect.",
                        live_year,
                        pinned_year_int,
                    )
                    if self._owns_sw_process:
                        self._try_exit_app(self.sw)
                    self.sw = None
                    self._owns_sw_process = False
                    self.connected_version = ""
                    self.connected_year = None
                    self.connected_pid = None
                elif self._owns_sw_process:
                    if self.cfg.sw_headless_mode:
                        return self._finalize_connection(
                            self.sw,
                            owns_process=True,
                            minimized_visible=keep_minimized_visible,
                        )
                    # Switching owned headless SW -> interactive: reveal existing owned instance
                    try:
                        self.sw.Visible = True
                        self._try_set_com_attr(self.sw, "UserControl", True)
                        self._try_set_com_attr(self.sw, "FrameState", 0)
                        return self._finalize_connection(self.sw, owns_process=True)
                    except Exception as exc:
                        logger.debug("Failed to reveal owned headless SW on mode switch: %s", exc)
                        self._try_exit_app(self.sw)
                        self.sw = None
                        self._owns_sw_process = False
                else:
                    # Non-owned user desktop SW: NEVER call ExitApp() or set Visible=False
                    if self.cfg.sw_headless_mode and self.cfg.sw_launch_policy == "spawn_dedicated":
                        # Detach cleanly before spawning an isolated dedicated instance
                        self.sw = None
                    elif self.cfg.sw_headless_mode:
                        return self._finalize_connection(self.sw, owns_process=False)
                    else:
                        self.sw.Visible = True
                        self._try_set_com_attr(self.sw, "UserControl", True)
                        return self._finalize_connection(self.sw, owns_process=False)
            else:
                self.sw = None
                self._owns_sw_process = False

        prog_ids = resolve_sw_prog_ids(self.cfg.sw_preferred_version)
        if self.cfg.sw_headless_mode:
            if self.cfg.sw_launch_policy == "spawn_dedicated":
                if avoid_pids is not None:
                    return self._spawn_isolated_sw_process(
                        avoid_pids=avoid_pids,
                        timeout_s=spawn_timeout_s,
                        cancel_event=cancel_event,
                        keep_minimized_visible=keep_minimized_visible,
                    )
                spawn_getters = (
                    (lambda pid: win32com.client.DispatchEx(pid)),
                    (lambda pid: win32com.client.Dispatch(pid)),
                )
                for getter in spawn_getters:
                    for prog_id in prog_ids:
                        spawned_app = None
                        try:
                            app = getter(prog_id)
                            if app is not None:
                                spawned_app = app
                                self._configure_headless_owned_app(app)
                                return self._finalize_connection(app, owns_process=True)
                        except Exception as exc:
                            logger.debug("Headless dedicated spawn failed for %s: %s", prog_id, exc)
                            self._try_exit_app(spawned_app)
                            continue
            else:
                # attach_or_spawn: attach to running SW first WITHOUT flipping Visible=False
                for prog_id in prog_ids:
                    try:
                        app = win32com.client.GetObject(Class=prog_id)
                        if app is not None:
                            return self._finalize_connection(app, owns_process=False)
                    except Exception as exc:
                        logger.debug("Headless attach failed for %s: %s", prog_id, exc)
                        continue
                for prog_id in prog_ids:
                    spawned_app = None
                    try:
                        app = win32com.client.Dispatch(prog_id)
                        if app is not None:
                            spawned_app = app
                            self._configure_headless_owned_app(app)
                            return self._finalize_connection(app, owns_process=True)
                    except Exception as exc:
                        logger.debug("Headless fallback spawn failed for %s: %s", prog_id, exc)
                        self._try_exit_app(spawned_app)
                        continue
        else:
            # Interactive mode: preserve existing attach-first behavior
            for prog_id in prog_ids:
                try:
                    app = win32com.client.GetObject(Class=prog_id)
                    if app is not None:
                        app.Visible = True
                        self._try_set_com_attr(app, "UserControl", True)
                        return self._finalize_connection(app, owns_process=False)
                except Exception as exc:
                    logger.debug("Interactive attach failed for %s: %s", prog_id, exc)
                    continue
            for prog_id in prog_ids:
                spawned_app = None
                try:
                    app = win32com.client.Dispatch(prog_id)
                    if app is not None:
                        spawned_app = app
                        app.Visible = True
                        self._try_set_com_attr(app, "UserControl", True)
                        return self._finalize_connection(app, owns_process=True)
                except Exception as exc:
                    logger.debug("Interactive spawn failed for %s: %s", prog_id, exc)
                    self._try_exit_app(spawned_app)
                    continue

        self.sw = None
        self._owns_sw_process = False
        self.connected_version = ""
        self.connected_year = None
        self.connected_pid = None
        pref_ver = str(self.cfg.sw_preferred_version or "").strip().lower()
        if pref_ver and pref_ver != "auto":
            return False, f"无法连接指定的 SolidWorks {pref_ver}，请先启动对应版本或将【目标 SolidWorks 版本】设为自动检测。"
        return False, "无法连接 SolidWorks，请先启动 SolidWorks (2016–2026)。"

    def shutdown(self, close_owned_sw: Optional[bool] = None) -> None:
        """Idempotently release COM references and optionally exit only an engine-owned SW instance."""
        should_exit = self._owns_sw_process and (
            self.cfg.sw_close_on_exit if close_owned_sw is None else bool(close_owned_sw)
        )
        sw_app = self.sw
        spawned_proc = self._spawned_proc
        self._spawned_proc = None
        if should_exit:
            if sw_app is not None:
                self._try_exit_app(sw_app)
            if spawned_proc is not None:
                self._terminate_spawned_proc(spawned_proc, grace_s=5.0)
        self.sw = None
        self._empty = None
        self._owns_sw_process = False
        self._isolated_spawn = False
        self.connected_version = ""
        self.connected_year = None
        self.connected_pid = None
        if self._coinitialized:
            try:
                if pythoncom is not None:
                    pythoncom.CoUninitialize()
            except Exception as exc:
                logger.debug("CoUninitialize failed during SolidWorksEngine.shutdown: %s", exc)
            finally:
                self._coinitialized = False

    @contextmanager
    def _headless_build_guard(self, logs: Optional[List[str]] = None) -> Iterator[None]:
        """Suppress dialogs and hide newly opened documents during headless builds, always restoring in finally."""
        if not self.cfg.sw_headless_mode or self.sw is None:
            yield
            return

        changed_input_dim = False
        set_cmd_in_progress = False
        hidden_doc_types: List[int] = []

        try:
            if self.cfg.sw_suppress_dialogs:
                with SolidWorksEngine._input_dim_lock:
                    if SolidWorksEngine._input_dim_refcount == 0:
                        try:
                            SolidWorksEngine._input_dim_saved_pref = bool(
                                self.sw.GetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE)
                            )
                        except Exception as exc:
                            SolidWorksEngine._input_dim_saved_pref = None
                            logger.debug("Failed to read swInputDimValOnCreate in headless guard: %s", exc)
                            if logs is not None:
                                logs.append(f"[提示] 无头模式读取尺寸输入弹窗开关失败: {exc}")
                    try:
                        self.sw.SetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE, False)
                        SolidWorksEngine._input_dim_refcount += 1
                        changed_input_dim = True
                    except Exception as exc:
                        logger.debug("Failed to toggle swInputDimValOnCreate in headless guard: %s", exc)
                        if logs is not None:
                            logs.append(f"[提示] 无头模式设置尺寸输入弹窗开关失败: {exc}")
                set_cmd_in_progress = self._try_set_com_attr(self.sw, "CommandInProgress", True)

            if self.cfg.sw_hide_documents:
                for doc_type in _SW_DOC_TYPES:
                    try:
                        self.sw.DocumentVisible(False, doc_type)
                        hidden_doc_types.append(doc_type)
                    except Exception as exc:
                        logger.debug("DocumentVisible(False, %d) failed: %s", doc_type, exc)
                        if logs is not None:
                            logs.append(f"[提示] 隐藏文档类型 {doc_type} 失败: {exc}")
            yield
        finally:
            for doc_type in hidden_doc_types:
                try:
                    self.sw.DocumentVisible(True, doc_type)
                except Exception as exc:
                    logger.debug("DocumentVisible(True, %d) restore failed: %s", doc_type, exc)
            if changed_input_dim:
                with SolidWorksEngine._input_dim_lock:
                    SolidWorksEngine._input_dim_refcount = max(
                        0, SolidWorksEngine._input_dim_refcount - 1
                    )
                    if (
                        SolidWorksEngine._input_dim_refcount == 0
                        and SolidWorksEngine._input_dim_saved_pref is not None
                    ):
                        saved = SolidWorksEngine._input_dim_saved_pref
                        SolidWorksEngine._input_dim_saved_pref = None
                        try:
                            self.sw.SetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE, saved)
                        except Exception as exc:
                            logger.debug("Failed to restore swInputDimValOnCreate: %s", exc)
            if set_cmd_in_progress:
                self._try_set_com_attr(self.sw, "CommandInProgress", False)

    @staticmethod
    def _safe_get_doc_title(doc, fallback: str = "") -> str:
        if doc is None:
            return fallback
        try:
            val = unwrap(doc.GetTitle)
            title = str(val or "").strip()
            return title if title else fallback
        except Exception as exc:
            logger.debug("GetTitle unavailable, using fallback %r: %s", fallback, exc)
            return fallback

    def _safe_close_doc(self, doc, cached_title: str = "") -> None:
        title = self._safe_get_doc_title(doc, fallback=cached_title)
        if not title or self.sw is None:
            return
        try:
            self.sw.CloseDoc(title)
        except Exception as exc:
            logger.debug("CloseDoc(%r) skipped: %s", title, exc)

    @staticmethod
    def _extract_positive_mass(val: object) -> Optional[float]:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0.0:
            return float(val)
        return None

    def _compute_doc_mass_kg(self, doc) -> float:
        """Compute part mass (kg) across SolidWorks 2016–2026 COM APIs."""
        ext = getattr(doc, "Extension", None)
        if ext is None:
            return 0.0

        def _try_mp2() -> Optional[float]:
            fn = getattr(ext, "CreateMassProperty2", None)
            if fn is None:
                return None
            mp = unwrap(fn)
            if not mp:
                return None
            try:
                _ = unwrap(mp.Recalculate)
            except Exception as exc:
                logger.debug("CreateMassProperty2.Recalculate skipped: %s", exc)
            return self._extract_positive_mass(unwrap(getattr(mp, "Mass", None)))

        def _try_mp1() -> Optional[float]:
            fn = getattr(ext, "CreateMassProperty", None)
            if fn is None:
                return None
            mp = unwrap(fn)
            if not mp:
                return None
            try:
                # True = MKS system units (kg / m / rad); False = active document units (e.g. grams on MMGS)
                mp.UseSystemUnits = True
            except Exception as exc:
                logger.debug("CreateMassProperty.UseSystemUnits skipped: %s", exc)
            return self._extract_positive_mass(unwrap(getattr(mp, "Mass", None)))

        def _try_get_mp_array(method_name: str, with_accuracy: bool) -> Optional[float]:
            fn = getattr(ext, method_name, None)
            if not callable(fn):
                return None
            if win32com is not None and pythoncom is not None:
                status = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            else:
                status = 0
            res = fn(1, status, False) if with_accuracy else fn(1, status)
            if isinstance(res, (tuple, list)) and len(res) > 5:
                return self._extract_positive_mass(res[5])
            return None

        if self.connected_year is not None and self.connected_year < 2020:
            attempts = (
                ("CreateMassProperty", _try_mp1),
                ("CreateMassProperty2", _try_mp2),
                ("GetMassProperties2", lambda: _try_get_mp_array("GetMassProperties2", True)),
                ("GetMassProperties", lambda: _try_get_mp_array("GetMassProperties", False)),
            )
        else:
            attempts = (
                ("CreateMassProperty2", _try_mp2),
                ("CreateMassProperty", _try_mp1),
                ("GetMassProperties2", lambda: _try_get_mp_array("GetMassProperties2", True)),
                ("GetMassProperties", lambda: _try_get_mp_array("GetMassProperties", False)),
            )

        for name, getter in attempts:
            try:
                mass = getter()
                if mass is not None:
                    return mass
            except Exception as exc:
                logger.debug("%s failed: %s", name, exc)
        return 0.0

    def _set_view_display_mode(
        self,
        view,
        use_parent: bool,
        mode: int,
        facetted: bool,
        edges: bool,
        cosmetic_thread_quality: bool = False,
    ) -> None:
        """Set drawing view display mode across SW 2016–2020 (SetDisplayMode3) and SW 2021+ (SetDisplayMode4)."""
        if view is None:
            return
        if self.connected_year is not None and self.connected_year < 2021:
            order = ("SetDisplayMode3", "SetDisplayMode4")
        else:
            order = ("SetDisplayMode4", "SetDisplayMode3")
        last_exc: Optional[Exception] = None
        for method_name in order:
            fn = getattr(view, method_name, None)
            if not callable(fn):
                continue
            try:
                if method_name == "SetDisplayMode4":
                    fn(use_parent, mode, facetted, edges, cosmetic_thread_quality)
                else:
                    fn(use_parent, mode, facetted, edges)
                return
            except Exception as exc:
                last_exc = exc
                logger.debug("%s failed, trying fallback: %s", method_name, exc)
        if last_exc is not None:
            raise last_exc

    @staticmethod
    def _get_sheet_properties(sheet):
        """Read drawing sheet properties via GetProperties2 (SW 2016+) with GetProperties fallback."""
        get_p2 = getattr(sheet, "GetProperties2", None)
        if get_p2 is not None:
            try:
                props = unwrap(get_p2)
                if props is not None:
                    return props
            except Exception as exc:
                logger.debug("GetProperties2 failed, falling back to GetProperties: %s", exc)
        return unwrap(sheet.GetProperties)

    @staticmethod
    def _set_custom_property(cpm, key: str, value: str) -> None:
        """Write custom property via Add3 (SW 2014+) with Add2 + Set fallback."""
        add3 = getattr(cpm, "Add3", None)
        if callable(add3):
            try:
                add3(key, 30, value, 1)
                return
            except Exception as exc:
                logger.debug("CustomPropertyManager.Add3 failed for %s, falling back to Add2/Set: %s", key, exc)
        add2 = getattr(cpm, "Add2", None)
        if callable(add2):
            add2(key, 30, value)
        set_fn = getattr(cpm, "Set", None)
        if callable(set_fn):
            set_fn(key, value)

    def _save_doc_silent(
        self,
        doc,
        path: str,
        logs: Optional[List[str]] = None,
        *,
        required: bool = True,
        label: str = "",
    ) -> bool:
        """Save doc silently via Extension.SaveAs3/SaveAs2/SaveAs when headless dialog suppression is active, else doc.SaveAs."""
        err_prefix = f"SolidWorks 保存 {label} 失败" if label else "SolidWorks 保存文件失败"
        prev_state = _snapshot_file_state(path)
        save_ext_err: Optional[Tuple[str, object]] = None
        if self.cfg.sw_headless_mode and self.cfg.sw_suppress_dialogs:
            ext = getattr(doc, "Extension", None)
            if ext is not None:
                if self.connected_year is not None and self.connected_year < 2019:
                    ext_candidates: Tuple[str, ...] = ("SaveAs",)
                elif self.connected_year is not None and self.connected_year < 2020:
                    ext_candidates = ("SaveAs2", "SaveAs")
                else:
                    ext_candidates = ("SaveAs3", "SaveAs2", "SaveAs")

                for method_name in ext_candidates:
                    save_fn = getattr(ext, method_name, None)
                    if not callable(save_fn):
                        continue
                    errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                    warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                    try:
                        if method_name == "SaveAs3":
                            ok = save_fn(path, 0, _SW_SAVE_AS_OPTIONS_SILENT, None, None, errs, warns)
                        elif method_name == "SaveAs2":
                            ok = save_fn(path, 0, _SW_SAVE_AS_OPTIONS_SILENT, None, "", False, errs, warns)
                        else:
                            ok = save_fn(path, 0, _SW_SAVE_AS_OPTIONS_SILENT, None, errs, warns)

                        if isinstance(ok, bool) and ok:
                            if not required or (os.path.isfile(path) and os.path.getsize(path) > 0):
                                return True
                            if logs is not None:
                                logs.append(f"{method_name} 返回成功但文件缺失或为空，回退至 SaveAs: {Path(path).name}")
                            if method_name == "SaveAs3":
                                break
                        elif ok is False:
                            err_val = getattr(errs, "value", errs)
                            if method_name == "SaveAs3" or save_ext_err is None:
                                save_ext_err = (method_name, err_val)
                            if logs is not None:
                                logs.append(f"{method_name} 返回 False (err={err_val})，回退至 SaveAs: {Path(path).name}")
                            if method_name == "SaveAs3":
                                break
                    except Exception as exc:
                        logger.debug("%s failed for %s, trying fallback: %s", method_name, path, exc)
                        if logs is not None:
                            logs.append(f"{method_name} 不可用，回退至 SaveAs ({Path(path).name}): {exc}")
        res = doc.SaveAs(path)
        save_as_rc = res
        if isinstance(res, bool):
            save_ok = res
        elif isinstance(res, int):
            save_ok = res == 0
        else:
            save_ok = True
        if not save_ok and isinstance(res, int) and not isinstance(res, bool):
            if _is_fresh_valid_saved_file(path, prev_state):
                exists_now, _mtime_ns, new_size = _snapshot_file_state(path)
                if exists_now and new_size > 0:
                    if logs is not None:
                        logs.append(
                            f"[警告] SolidWorks SaveAs 返回非零状态码 ({res})，但文件已成功写入 ({new_size} 字节): {Path(path).name}"
                        )
                    return True
        missing_or_empty = required and save_ok and not (os.path.isfile(path) and os.path.getsize(path) > 0)
        if not save_ok or missing_or_empty:
            lock_exists = False
            try:
                target = Path(path)
                lock_exists = (target.parent / f"~${target.name}").exists()
            except OSError:
                lock_exists = False
            detail_parts: List[str] = []
            if save_ext_err is not None:
                detail_parts.append(f"{save_ext_err[0]} err={save_ext_err[1]}")
            has_int_rc = (not save_ok) and isinstance(save_as_rc, int)
            if not save_ok and not has_int_rc:
                detail_parts.append(f"SaveAs rc={save_as_rc}")
            elif missing_or_empty:
                detail_parts.append("文件缺失或为空")
            if lock_exists:
                detail_parts.append("检测到锁文件 ~$，目标文件可能正被另一个 SolidWorks 窗口打开占用")
            code_suffix = f" (code={save_as_rc})" if has_int_rc else ""
            detail_str = f"（{'；'.join(detail_parts)}）" if detail_parts else ""
            msg = f"{err_prefix}{code_suffix}{detail_str}: {path}"
            if logs is not None:
                logs.append(f"[错误] {msg}")
            if required or missing_or_empty:
                raise RuntimeError(msg)
            return False
        return True

    def _save_doc(self, doc, path: str, label: str = "", logs: Optional[List[str]] = None) -> None:
        self._save_doc_silent(doc, path, logs, required=True, label=label)

    def _export_preview_png(self, doc, png_path: str, label: str, logs: List[str]) -> str:
        """Export a 3D or drawing preview PNG, respecting headless preview policies."""
        if not png_path:
            return ""
        if self.cfg.sw_headless_mode:
            if not self.cfg.sw_export_previews_in_headless:
                logs.append(f"无头模式已关闭预览导出，跳过 {label} 预览 PNG。")
                return ""
            try:
                os.remove(png_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("Could not clear pre-existing preview PNG %s: %s", png_path, exc)
            try:
                ok = self._save_doc_silent(doc, png_path, logs, required=False)
            except Exception as exc:
                logs.append(f"[警告] 无头模式导出 {label} 预览 PNG 失败（已忽略，不影响 CAD 输出）: {exc}")
                return ""
            if not ok or not os.path.isfile(png_path) or os.path.getsize(png_path) <= 0:
                logs.append(f"[警告] 无头模式未生成有效 {label} 预览 PNG（保存失败、文件缺失或为 0 字节，已忽略）: {Path(png_path).name}")
                return ""
            return png_path
        self._save_doc_silent(doc, png_path, logs, required=False)
        return png_path

    def _is_template_compatible_with_year(self, path_str: str) -> bool:
        """Return True when path_str is not a standard ProgramData template newer than connected_year."""
        if self.connected_year is None:
            return True
        tpl_year = solidworks_year_from_template_path(path_str)
        return tpl_year is None or tpl_year <= self.connected_year

    def _resolve_template(
        self,
        configured_path: str,
        role: str,
        logs: Optional[List[str]] = None,
    ) -> str:
        """Resolve an existing SolidWorks template path compatible with connected_year."""
        cfg_path = (configured_path or "").strip()
        cfg_compat = self._is_template_compatible_with_year(cfg_path)
        if cfg_path and os.path.isfile(cfg_path) and cfg_compat:
            return cfg_path
        if not cfg_compat and logs is not None:
            tpl_year = solidworks_year_from_template_path(cfg_path)
            logs.append(
                f"[警告] 配置的模板属于 SolidWorks {tpl_year}，高于当前连接的 SolidWorks {self.connected_year}（低版本无法打开高版本模板），正在查找兼容模板: {cfg_path}"
            )

        try:
            detected = detect_solidworks_templates(
                preferred_year=self.connected_year,
                max_year=self.connected_year,
            )
        except TypeError:
            detected = detect_solidworks_templates(preferred_year=self.connected_year)
        fallback_roles = (role,) if role == "part" else (role, "a4" if role == "a3" else "a3")
        for cand_role in fallback_roles:
            cand = detected.get(cand_role, "")
            if not cand or not os.path.isfile(cand):
                continue
            if not self._is_template_compatible_with_year(cand):
                continue
            if logs is not None:
                logs.append(f"模板路径不存在或不兼容，已自动切换为本机 SolidWorks 模板: {cand}")
            return cand

        if self.sw is not None:
            pref_id = _SW_DEFAULT_TEMPLATE_PART if role == "part" else _SW_DEFAULT_TEMPLATE_DRAWING
            try:
                pref_path = str(self.sw.GetUserPreferenceStringValue(pref_id) or "").strip()
                if pref_path and os.path.isfile(pref_path):
                    if self._is_template_compatible_with_year(pref_path):
                        if logs is not None:
                            logs.append(f"模板路径不存在或不兼容，已自动切换为 SolidWorks 默认模板: {pref_path}")
                        return pref_path
                    if logs is not None:
                        logs.append(
                            f"[警告] 跳过不兼容的高版本默认模板（SolidWorks {solidworks_year_from_template_path(pref_path)} > {self.connected_year}）: {pref_path}"
                        )
            except Exception as exc:
                if logs is not None:
                    logs.append(f"读取 SolidWorks 默认模板首选项失败 (id={pref_id}): {exc}")

            doc_type = 1 if role == "part" else 3
            try:
                com_tpl = self.sw.GetDocumentTemplate(doc_type, "", 0, 0.0, 0.0)
                if isinstance(com_tpl, str) and com_tpl.strip() and os.path.isfile(com_tpl.strip()):
                    tpl_resolved = com_tpl.strip()
                    if self._is_template_compatible_with_year(tpl_resolved):
                        if logs is not None:
                            logs.append(f"模板路径不存在或不兼容，已通过 GetDocumentTemplate 获取默认模板: {tpl_resolved}")
                        return tpl_resolved
                    if logs is not None:
                        logs.append(
                            f"[警告] 跳过 GetDocumentTemplate 返回的不兼容高版本模板（SolidWorks {solidworks_year_from_template_path(tpl_resolved)} > {self.connected_year}）: {tpl_resolved}"
                        )
            except Exception as exc:
                if logs is not None:
                    logs.append(f"调用 SolidWorks GetDocumentTemplate 失败 (type={doc_type}): {exc}")

        missing_label = cfg_path or f"(未配置 {role} 模板)"
        raise FileNotFoundError(
            f"找不到兼容的 SolidWorks 模板文件: {missing_label}。"
            "请在【系统设置】中配置有效路径，或点击【自动探测本机模板】。"
        )

    def ensure_connected(self):
        if self._isolated_spawn:
            if self.sw is None or not self._is_sw_alive(self.sw):
                raise RuntimeError(
                    "独立并发 SolidWorks 实例已断开或无响应，已阻止回退连接到主实例。"
                )
            return
        if self.sw is None:
            ok, msg = self.connect()
            if not ok:
                raise RuntimeError(msg)
        else:
            try:
                _ = unwrap(self.sw.RevisionNumber)
            except Exception:
                ok, msg = self.connect()
                if not ok:
                    raise RuntimeError(msg)

    def open_document_in_ui(self, filepath: str) -> None:
        self.ensure_connected()
        ext = Path(filepath).suffix.lower()
        doc_type = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}.get(ext, 1)
        self._try_set_com_attr(self.sw, "Visible", True)
        self._try_set_com_attr(self.sw, "UserControl", True)
        try:
            self.sw.DocumentVisible(True, doc_type)
        except Exception as exc:
            logger.debug("DocumentVisible(True, %d) failed before OpenDoc6: %s", doc_type, exc)
        errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        doc = self.sw.OpenDoc6(filepath, doc_type, 0, "", errs, warns)
        if doc is None:
            raise RuntimeError(f"SolidWorks 未能打开文件 (err={getattr(errs, 'value', errs)}): {filepath}")
        self.sw.ActivateDoc3(unwrap(doc.GetTitle), False, 0, errs)

    # ------------------------------------------------------------------
    # Low-level COM helpers
    # ------------------------------------------------------------------
    def _select_plane(self, doc, plane_key: str) -> bool:
        mapping = {
            "front": (["前视基准面", "Front Plane", "前基准面"], 0),
            "top": (["上视基准面", "Top Plane", "上基准面"], 1),
            "right": (["右视基准面", "Right Plane", "右基准面"], 2),
        }
        names, ref_idx = mapping.get(plane_key.lower(), (["前视基准面", "Front Plane"], 0))
        for n in names:
            if doc.Extension.SelectByID2(n, "PLANE", 0, 0, 0, False, 0, self._empty, 0):
                return True
        # Language-independent fallback by RefPlane index
        refs = []
        f = unwrap(doc.FirstFeature)
        while f is not None and len(refs) <= ref_idx:
            if unwrap(f.GetTypeName2) == "RefPlane":
                refs.append(f)
            f = unwrap(f.GetNextFeature)
        if ref_idx < len(refs):
            return bool(refs[ref_idx].Select2(False, 0))
        return False

    def _find_last_sketch(self, doc) -> Optional[str]:
        f = unwrap(doc.FirstFeature)
        last = None
        while f is not None:
            if unwrap(f.GetTypeName2) == "ProfileFeature":
                last = f.Name
            f = unwrap(f.GetNextFeature)
        return last

    def _insert_offset_ref_plane(self, doc, base_plane: str, offset_mm: float):
        """Create and select a reference plane offset by `offset_mm` from `base_plane`."""
        doc.ClearSelection2(True)
        assert self._select_plane(doc, base_plane), f"无法选中基准面: {base_plane}"
        ref_plane = doc.FeatureManager.InsertRefPlane(8, offset_mm / 1000.0, 0, 0, 0, 0)
        assert ref_plane is not None, f"无法从 {base_plane} 偏移 {offset_mm:g}mm 创建基准面"
        doc.ClearSelection2(True)
        selected = False
        try:
            selected = bool(ref_plane.Select2(False, 0))
        except Exception:
            selected = False
        if not selected:
            last_ref = None
            f = unwrap(doc.FirstFeature)
            while f is not None:
                if unwrap(f.GetTypeName2) == "RefPlane":
                    last_ref = f
                f = unwrap(f.GetNextFeature)
            if last_ref is not None:
                last_ref.Select2(False, 0)
        return ref_plane

    def _extrude_boss(
        self,
        doc,
        sk_name: str,
        depth_mm: float,
        mid_plane: bool = False,
        merge: bool = True,
    ):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        end_cond = 6 if mid_plane else 0
        merge_flag = bool(merge)
        feat = doc.FeatureManager.FeatureExtrusion2(
            True, False, False, end_cond, 0,
            depth_mm / 1000.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            merge_flag, True, True, 0, 0.0, False,
        )
        if feat is None and merge_flag:
            doc.ClearSelection2(True)
            doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
            feat = doc.FeatureManager.FeatureExtrusion2(
                True, False, False, end_cond, 0,
                depth_mm / 1000.0, 0.0,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False,
                False, True, True, 0, 0.0, False,
            )
            if feat is not None:
                self._active_logs.append(
                    f"提示：凸台拉伸 {sk_name} 合并实体失败（可能存在零厚度接缝），已自动改用独立实体(merge=False)重建成功"
                )
        if feat is None:
            self._failed_boss_count += 1
            detail = f"凸台拉伸失败: {sk_name} (depth={depth_mm:g}mm, mid_plane={mid_plane})"
            self._failed_feature_details.append(detail)
            self._active_logs.append(f"警告：{detail}，FeatureExtrusion2 返回 None。")
        return feat

    def _extrude_cut_through_all(self, doc, sk_name: str):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        feat = doc.FeatureManager.FeatureCut3(
            False, False, False, 1, 1, 0.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            False, True, True,
            False, False, False,
            0, 0.0, False,
        )
        if feat is None:
            doc.ClearSelection2(True)
            doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
            feat = doc.FeatureManager.FeatureCut3(
                False, False, False, 0, 0, 0.5, 0.5,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False,
                False, True, True,
                False, False, False,
                0, 0.0, False,
            )
        if feat is None:
            self._failed_cut_count += 1
            detail = f"贯穿切除失败: {sk_name}"
            self._failed_feature_details.append(detail)
            self._active_logs.append(f"警告：{detail}，FeatureCut3 返回 None。")
        return feat

    def _extrude_cut_blind(
        self,
        doc,
        sk_name: str,
        depth_mm: float,
        flip_dir: bool = False,
        allow_auto_flip: bool = True,
    ):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        feat = doc.FeatureManager.FeatureCut3(
            True, False, flip_dir, 0, 0, depth_mm / 1000.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            False, True, True,
            False, False, False,
            0, 0.0, False,
        )
        if feat is None and allow_auto_flip:
            doc.ClearSelection2(True)
            doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
            feat = doc.FeatureManager.FeatureCut3(
                True, False, not flip_dir, 0, 0, depth_mm / 1000.0, 0.0,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False,
                False, True, True,
                False, False, False,
                0, 0.0, False,
            )
            if feat is not None:
                self._active_logs.append(
                    f"盲孔切除方向自动翻转重试成功: {sk_name} (flip_dir={not flip_dir}, depth={depth_mm:g}mm)"
                )
        if feat is None:
            self._failed_cut_count += 1
            detail = f"盲孔切除失败: {sk_name} (depth={depth_mm:g}mm)"
            self._failed_feature_details.append(detail)
            dir_desc = "双向" if allow_auto_flip else f"单向(flip_dir={flip_dir})"
            self._active_logs.append(
                f"警告：盲孔切除失败 {sk_name} (depth={depth_mm:g}mm, {dir_desc})，FeatureCut3 返回 None。"
            )
        return feat

    def _revolve_boss(self, doc, sk_name: str, angle_deg: float = 360.0):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        return doc.FeatureManager.FeatureRevolve2(
            True, True, False, False, False, False,
            0, 0, math.radians(angle_deg), 0.0,
            False, False, 0.01, 0.01, 0, 0.0, 0.0, True, True, True,
        )

    def _apply_material(self, doc, material_str: str) -> None:
        m = (material_str or "").upper()
        if any(k in m for k in ("HT250", "HT200", "QT", "铸铁")):
            cands = ["灰铸铁", "Gray Cast Iron"]
        elif any(k in m for k in ("45", "40CR", "1045")):
            cands = ["AISI 1045 钢，冷拔", "AISI 1045 Steel, cold drawn", "普通碳钢"]
        elif any(k in m for k in ("304", "316", "不锈钢")):
            cands = ["AISI 304", "普通碳钢"]
        elif any(k in m for k in ("6061", "AL", "铝")):
            cands = ["6061 合金", "6061 Alloy"]
        else:
            cands = ["普通碳钢", "Plain Carbon Steel"]
        for cname in cands:
            try:
                doc.SetMaterialPropertyName2("", MAT_DB, cname)
                break
            except Exception:
                continue

    def _resolve_model_view_names(self, part_doc) -> dict:
        names = list(unwrap(part_doc.GetModelViewNames) or [])
        def pick(cands, fallback):
            for c in cands:
                if c in names:
                    return c
            return fallback
        return {
            "front": pick(["*前视", "*Front"], "*前视"),
            "back": pick(["*后视", "*Back"], "*后视"),
            "left": pick(["*左视", "*Left"], "*左视"),
            "right": pick(["*右视", "*Right"], "*右视"),
            "top": pick(["*上视", "*Top"], "*上视"),
            "iso": pick(["*等轴测", "*Isometric"], "*等轴测"),
        }

    @classmethod
    def _iter_brep_circular_edges(cls, doc) -> List[Tuple[object, Tuple[float, ...]]]:
        """Collect (edge, circle_params) pairs from solid bodies safely on COM & mocks."""
        out: List[Tuple[object, Tuple[float, ...]]] = []
        if doc is None:
            return out
        try:
            get_bodies = getattr(doc, "GetBodies2", None)
            if get_bodies is None:
                return out
            bodies = get_bodies(0, True) if callable(get_bodies) else get_bodies
            if not bodies:
                return out
            for body in bodies:
                if body is None:
                    continue
                edges_raw = getattr(body, "GetEdges", None)
                if edges_raw is None:
                    continue
                edges = cls._safe_call_zero_arg(edges_raw)
                if not edges:
                    continue
                for edge in edges:
                    if edge is None:
                        continue
                    curve_raw = getattr(edge, "GetCurve", None)
                    if curve_raw is None:
                        continue
                    curve = cls._safe_call_zero_arg(curve_raw)
                    if curve is None:
                        continue
                    is_circle_raw = getattr(curve, "IsCircle", None)
                    if is_circle_raw is None or not bool(cls._safe_call_zero_arg(is_circle_raw)):
                        continue
                    params_raw = getattr(curve, "CircleParams", None)
                    if params_raw is None:
                        continue
                    params = cls._safe_call_zero_arg(params_raw)
                    if not isinstance(params, (tuple, list)) or len(params) < 7:
                        continue
                    try:
                        vals = tuple(float(p) for p in params[:7])
                    except (TypeError, ValueError):
                        continue
                    if not all(math.isfinite(v) for v in vals):
                        continue
                    out.append((edge, vals))
        except Exception as exc:
            logger.debug("_iter_brep_circular_edges skipped: %s", exc)
        return out

    @classmethod
    def _select_preferred_front_view_key(cls, doc, bbox_raw) -> str:
        """Choose 'back' when the -Z face has strictly more circular/machined edges than +Z.

        `bbox_raw` is expected in mm (xmin, ymin, zmin, xmax, ymax, zmax).
        """
        try:
            if not bbox_raw or len(bbox_raw) < 6:
                return "front"
            zmin = float(bbox_raw[2])
            zmax = float(bbox_raw[5])
            if not (math.isfinite(zmin) and math.isfinite(zmax)):
                return "front"
            dz = zmax - zmin
            if dz <= 1e-3:
                return "front"
            z_mid = (zmin + zmax) / 2.0
            margin = 0.1 * dz
            neg_z = 0
            pos_z = 0
            for _edge, params in cls._iter_brep_circular_edges(doc):
                cz_mm = params[2] * 1000.0
                if cz_mm < z_mid - margin:
                    neg_z += 1
                elif cz_mm > z_mid + margin:
                    pos_z += 1
            return "back" if neg_z > pos_z else "front"
        except Exception as exc:
            logger.debug("_select_preferred_front_view_key fallback to 'front': %s", exc)
            return "front"

    @classmethod
    def _inspect_brep_circle_axes(cls, doc) -> Dict[str, Any]:
        """Inspect circular B-Rep edges to infer axis counts and multi-depth bore complexity."""
        z_depths: Set[float] = set()
        y_depths: Set[float] = set()
        z_count = 0
        y_count = 0
        x_count = 0
        for _edge, params in cls._iter_brep_circular_edges(doc):
            cx_mm, cy_mm, cz_mm = params[0] * 1000.0, params[1] * 1000.0, params[2] * 1000.0
            nx, ny, nz = params[3], params[4], params[5]
            if abs(nz) > 0.8:
                z_count += 1
                z_depths.add(round(cz_mm * 2.0) / 2.0)
            elif abs(ny) > 0.8:
                y_count += 1
                y_depths.add(round(cy_mm * 2.0) / 2.0)
            elif abs(nx) > 0.8:
                x_count += 1
        sorted_z = sorted(z_depths)
        sorted_y = sorted(y_depths)
        return {
            "z_axis_count": z_count,
            "y_axis_count": y_count,
            "x_axis_count": x_count,
            "z_depths_mm": sorted_z,
            "y_depths_mm": sorted_y,
            "has_top_axis_circles": y_count > 0,
            "has_multi_depth_z_bores": len(sorted_z) >= 2,
        }

    # ------------------------------------------------------------------
    # Parametric 3D Builders
    # ------------------------------------------------------------------
    def _build_plate(self, doc, spec: PlateSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)
            L, W = spec.length_mm, spec.width_mm
            c = max(0.0, min(spec.corner_chamfer_mm, L / 3.0, W / 3.0))
            if c > 0.01:
                pts = [
                    (-L / 2 + c, 0), (L / 2 - c, 0),
                    (L / 2, c), (L / 2, W - c),
                    (L / 2 - c, W), (-L / 2 + c, W),
                    (-L / 2, W - c), (-L / 2, c),
                ]
                for i in range(len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % len(pts)]
                    sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            else:
                sm.CreateCornerRectangle(-L / 2000.0, 0.0, 0.0, L / 2000.0, W / 1000.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            boss = self._extrude_boss(doc, sk1, spec.thickness_mm)
            assert boss is not None, "板件拉伸失败"
            boss.Name = f"板主体_{L:.0f}x{W:.0f}x{spec.thickness_mm:g}"
            logs.append(f"创建板件主体: {L}×{W}×{spec.thickness_mm} mm")

            # Cut through holes
            through_holes = [h for h in spec.holes if h.through_all or not h.depth_mm]
            blind_holes = [h for h in spec.holes if (not h.through_all) and h.depth_mm]

            if through_holes:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for h in through_holes:
                    hx = (h.x_mm - L / 2.0) if spec.origin_mode == "bottom_left" else h.x_mm
                    hy = h.y_mm
                    sm.CreateCircleByRadius(hx / 1000.0, hy / 1000.0, 0.0, (h.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk_h = self._find_last_sketch(doc)
                cut_h = self._extrude_cut_through_all(doc, sk_h)
                if cut_h:
                    cut_h.Name = f"通孔_{len(through_holes)}处"
                logs.append(f"切除通孔 {len(through_holes)} 个")

            for idx, bh in enumerate(blind_holes, start=1):
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                hx = (bh.x_mm - L / 2.0) if spec.origin_mode == "bottom_left" else bh.x_mm
                sm.CreateCircleByRadius(hx / 1000.0, bh.y_mm / 1000.0, 0.0, (bh.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk_b = self._find_last_sketch(doc)
                cb = self._extrude_cut_blind(doc, sk_b, bh.depth_mm or spec.thickness_mm)
                if cb:
                    cb.Name = f"盲孔_{idx}"

            # Cut oblong slots
            if spec.slots:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for sl in spec.slots:
                    x1 = (sl.x1_mm - L / 2.0) if spec.origin_mode == "bottom_left" else sl.x1_mm
                    x2 = (sl.x2_mm - L / 2.0) if spec.origin_mode == "bottom_left" else sl.x2_mm
                    sm.CreateSketchSlot(
                        0, 0, sl.width_mm / 1000.0,
                        x1 / 1000.0, sl.y1_mm / 1000.0, 0.0,
                        x2 / 1000.0, sl.y2_mm / 1000.0, 0.0,
                        0.0, 0.0, 0.0, 1, False,
                    )
                sm.InsertSketch(True)
                sk_s = self._find_last_sketch(doc)
                cut_s = self._extrude_cut_through_all(doc, sk_s)
                if cut_s:
                    cut_s.Name = f"长圆槽_{len(spec.slots)}处"
                logs.append(f"切除长圆槽 {len(spec.slots)} 个")
        finally:
            sm.AddToDB = False

    def _build_shaft_or_bolt(self, doc, spec: ShaftOrBoltSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)

            r_in = max(0.0, spec.bore_diameter_mm / 2.0)
            pts: List[Tuple[float, float]] = [(0.0, r_in)]
            cur_x = 0.0
            thread_targets = []

            for st in spec.steps:
                r = st.diameter_mm / 2.0
                lc = max(0.0, min(st.left_chamfer_mm, r - r_in - 0.1, st.length_mm / 3.0))
                rc = max(0.0, min(st.right_chamfer_mm, r - r_in - 0.1, st.length_mm / 3.0))
                if lc > 0.01:
                    pts.append((cur_x, max(r_in + 0.1, r - lc)))
                    pts.append((cur_x + lc, r))
                else:
                    pts.append((cur_x, r))
                if rc > 0.01:
                    pts.append((cur_x + st.length_mm - rc, r))
                    pts.append((cur_x + st.length_mm, max(r_in + 0.1, r - rc)))
                else:
                    pts.append((cur_x + st.length_mm, r))

                if st.is_threaded:
                    minor = st.thread_minor_dia_mm or (st.diameter_mm - 2.7)
                    thread_targets.append((cur_x + lc, r, st.length_mm - lc - rc, minor, st.thread_spec or f"M{st.diameter_mm:g}"))
                cur_x += st.length_mm

            pts.append((cur_x, r_in))

            # Clean consecutive duplicate points
            clean_pts = [pts[0]]
            for p in pts[1:]:
                if math.hypot(p[0] - clean_pts[-1][0], p[1] - clean_pts[-1][1]) > 1e-4:
                    clean_pts.append(p)

            for i in range(len(clean_pts)):
                x1, y1 = clean_pts[i]
                x2, y2 = clean_pts[(i + 1) % len(clean_pts)]
                sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (cur_x + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)

            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "轴/螺栓旋转建模失败"
            rev.Name = f"旋转主体_L{cur_x:.0f}"
            logs.append(f"创建轴/螺栓主体: {len(spec.steps)} 段, 总长 {cur_x:g} mm")

            # Add cosmetic threads
            for tx, tr, tlen, tminor, tspec in thread_targets:
                doc.ClearSelection2(True)
                if doc.Extension.SelectByID2("", "EDGE", tx / 1000.0, tr / 1000.0, 0.0, False, 0, self._empty, 0):
                    try:
                        # BlindType=1 (UpToNext) auto-directs into solid cylinder
                        ct = doc.FeatureManager.InsertCosmeticThread2(1, tlen / 1000.0, tminor / 1000.0, tspec)
                        if ct:
                            logs.append(f"添加装饰螺纹线: {tspec} (小径 Ø{tminor:g})")
                    except Exception as e:
                        logs.append(f"装饰螺纹线提示: {e}")

            # Optional symmetric wrench flats
            max_r = max((st.diameter_mm / 2.0 for st in spec.steps), default=50.0)
            for idx_wf, wf in enumerate(spec.wrench_flats, start=1):
                if wf.x_end_mm <= wf.x_start_mm or wf.across_flats_mm <= 0.0:
                    continue
                plane = "top" if int(round(wf.angle_deg)) % 180 == 90 else "front"
                assert self._select_plane(doc, plane), f"无法选中基准面: {plane}"
                sm.InsertSketch(True)
                half_af = wf.across_flats_mm / 2.0
                outer_y = max(max_r + 10.0, half_af + 10.0)
                sm.CreateCornerRectangle(
                    wf.x_start_mm / 1000.0, half_af / 1000.0, 0.0,
                    wf.x_end_mm / 1000.0, outer_y / 1000.0, 0.0,
                )
                sm.CreateCornerRectangle(
                    wf.x_start_mm / 1000.0, -outer_y / 1000.0, 0.0,
                    wf.x_end_mm / 1000.0, -half_af / 1000.0, 0.0,
                )
                sm.InsertSketch(True)
                sk_wf = self._find_last_sketch(doc)
                cut_wf = self._extrude_cut_through_all(doc, sk_wf)
                if cut_wf:
                    cut_wf.Name = f"扳手扁方_{idx_wf}_S{wf.across_flats_mm:g}"
                logs.append(f"切除扳手扁方: S{wf.across_flats_mm:g} (X={wf.x_start_mm:g}..{wf.x_end_mm:g} mm)")

            # Optional axial end-face holes / bolt-circle patterns
            for idx_eh, eh in enumerate(spec.end_bolt_holes, start=1):
                if eh.count < 1 or eh.diameter_mm <= 0.0 or eh.depth_mm <= 0.0:
                    continue
                if eh.end == "right":
                    self._insert_offset_ref_plane(doc, "right", cur_x)
                    flip_dir = True
                else:
                    doc.ClearSelection2(True)
                    assert self._select_plane(doc, "right"), "无法选中右视基准面"
                    flip_dir = False
                sm.InsertSketch(True)
                pcd_r = max(0.0, eh.pcd_mm / 2.0)
                hr = eh.diameter_mm / 2.0
                if eh.count == 1 or pcd_r <= 0.05:
                    ang = math.radians(eh.start_angle_deg)
                    sm.CreateCircleByRadius(
                        (pcd_r * math.cos(ang)) / 1000.0,
                        (pcd_r * math.sin(ang)) / 1000.0,
                        0.0,
                        hr / 1000.0,
                    )
                else:
                    for k in range(eh.count):
                        ang = math.radians(eh.start_angle_deg) + 2.0 * math.pi * k / eh.count
                        sm.CreateCircleByRadius(
                            (pcd_r * math.cos(ang)) / 1000.0,
                            (pcd_r * math.sin(ang)) / 1000.0,
                            0.0,
                            hr / 1000.0,
                        )
                sm.InsertSketch(True)
                sk_eh = self._find_last_sketch(doc)
                cut_eh = self._extrude_cut_blind(doc, sk_eh, eh.depth_mm, flip_dir=flip_dir)
                if cut_eh is None:
                    cut_eh = self._extrude_cut_blind(doc, sk_eh, eh.depth_mm, flip_dir=not flip_dir)
                if cut_eh:
                    end_cn = "右端" if eh.end == "right" else "左端"
                    cut_eh.Name = f"{end_cn}孔_{idx_eh}_{eh.count}xØ{eh.diameter_mm:g}"
                logs.append(
                    f"切除{('右端' if eh.end == 'right' else '左端')}轴向孔: "
                    f"{eh.count}×Ø{eh.diameter_mm:g} 深{eh.depth_mm:g}mm"
                    + (f" (PCD Ø{eh.pcd_mm:g})" if eh.pcd_mm > 0.1 else "")
                )

            # Optional radial cross-holes / oil holes
            step_spans: List[Tuple[float, float, float]] = []
            sx_acc = 0.0
            for st in spec.steps:
                step_spans.append((sx_acc, sx_acc + st.length_mm, st.diameter_mm / 2.0))
                sx_acc += st.length_mm

            for idx_rh, rh in enumerate(spec.radial_holes, start=1):
                if rh.diameter_mm <= 0.0:
                    continue
                plane = "top" if int(round(rh.angle_deg)) % 180 == 90 else "front"
                is_blind_radial = (not rh.through_all) and bool(rh.depth_mm and rh.depth_mm > 0.0)
                if is_blind_radial:
                    r_local = max_r
                    for sx0, sx1, sr in step_spans:
                        if sx0 - 1e-6 <= rh.x_mm <= sx1 + 1e-6:
                            r_local = sr
                            break
                    self._insert_offset_ref_plane(doc, plane, r_local)
                else:
                    assert self._select_plane(doc, plane), f"无法选中基准面: {plane}"
                sm.InsertSketch(True)
                sm.CreateCircleByRadius(rh.x_mm / 1000.0, 0.0, 0.0, (rh.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk_rh = self._find_last_sketch(doc)
                if not is_blind_radial:
                    cut_rh = self._extrude_cut_through_all(doc, sk_rh)
                else:
                    cut_rh = self._extrude_cut_blind(doc, sk_rh, rh.depth_mm, flip_dir=True)
                    if cut_rh is None:
                        cut_rh = self._extrude_cut_blind(doc, sk_rh, rh.depth_mm, flip_dir=False)
                if cut_rh:
                    cut_rh.Name = f"径向孔_{idx_rh}_Ø{rh.diameter_mm:g}"
                logs.append(
                    f"切除径向孔: Ø{rh.diameter_mm:g} @ X={rh.x_mm:g}mm "
                    + ("贯穿" if not is_blind_radial else f"深{rh.depth_mm:g}mm")
                )
        finally:
            sm.AddToDB = False

    def _build_v_pulley(self, doc, spec: VPulleySpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)

            half_ang = math.radians(spec.groove_angle_deg / 2.0)
            r_bore = spec.bore_diameter_mm / 2.0
            r_hub = spec.hub_diameter_mm / 2.0
            r_root = spec.root_diameter_mm / 2.0
            r_pitch = spec.pitch_diameter_mm / 2.0
            r_out = spec.outer_diameter_mm / 2.0

            hw_pitch = spec.datum_width_mm / 2.0
            hw_out = hw_pitch + (r_out - r_pitch) * math.tan(half_ang)
            hw_root = max(0.5, hw_pitch - (r_pitch - r_root) * math.tan(half_ang))

            total_w = spec.total_width_mm
            rim_w = spec.rim_width_mm
            if spec.hub_side == "left":
                rim_x0, rim_x1 = total_w - rim_w, total_w
            elif spec.hub_side == "right":
                rim_x0, rim_x1 = 0.0, rim_w
            elif spec.hub_side == "both":
                pad = (total_w - rim_w) / 2.0
                rim_x0, rim_x1 = pad, pad + rim_w
            else:
                rim_x0, rim_x1 = 0.0, total_w

            # Compute groove centers from right rim face leftward
            n_g = max(1, spec.groove_count)
            g_right = rim_x1 - spec.right_groove_offset_mm
            g_centers = sorted([g_right - i * spec.groove_pitch_mm for i in range(n_g)])

            pts: List[Tuple[float, float]] = [(0.0, r_bore)]
            if rim_x0 > 0.01:
                pts.extend([(0.0, r_hub), (rim_x0, r_hub), (rim_x0, r_out)])
            else:
                pts.append((0.0, r_out))

            for gx in g_centers:
                pts.extend([
                    (gx - hw_out, r_out),
                    (gx - hw_root, r_root),
                    (gx + hw_root, r_root),
                    (gx + hw_out, r_out),
                ])

            if total_w - rim_x1 > 0.01:
                pts.extend([(rim_x1, r_out), (rim_x1, r_hub), (total_w, r_hub), (total_w, r_bore)])
            else:
                pts.extend([(total_w, r_out), (total_w, r_bore)])

            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (total_w + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)

            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "皮带轮旋转建模失败"
            rev.Name = f"皮带轮主体_{n_g}槽"
            logs.append(f"创建 {n_g} 槽 V 带轮: Ø{spec.outer_diameter_mm:g}/Ø{spec.pitch_diameter_mm:g}/Ø{spec.root_diameter_mm:g}, 宽 {total_w:g} mm")

            # Optional Keyway cut on Right Plane
            if spec.keyway_width_mm > 0.1 and spec.keyway_total_height_mm > spec.bore_diameter_mm:
                assert self._select_plane(doc, "right"), "无法选中右视基准面"
                sm.InsertSketch(True)
                kw_half = spec.keyway_width_mm / 2.0
                kw_top_y = spec.keyway_total_height_mm - r_bore  # bore bottom is -r_bore -> top is total_h - r_bore
                sm.CreateCornerRectangle(-kw_half / 1000.0, 0.0, 0.0, kw_half / 1000.0, kw_top_y / 1000.0, 0.0)
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_kw = self._extrude_cut_through_all(doc, sk2)
                if cut_kw:
                    cut_kw.Name = f"键槽_{spec.keyway_width_mm:g}x{spec.keyway_total_height_mm:g}"
                logs.append(f"切除键槽: 宽 {spec.keyway_width_mm:g}, 孔底至槽顶 {spec.keyway_total_height_mm:g} mm")
        finally:
            sm.AddToDB = False

    def _build_bushing_or_flange(self, doc, spec: BushingOrFlangeSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front")
            sm.InsertSketch(True)
            r_out = spec.outer_diameter_mm / 2.0
            r_bore = max(0.0, spec.bore_diameter_mm / 2.0)
            L = spec.total_length_mm
            has_hub = (
                spec.hub_diameter_mm > 0.1
                and 0.0 < spec.hub_length_mm < L
                and abs(spec.hub_diameter_mm - spec.outer_diameter_mm) > 0.1
            )
            r_hub = (spec.hub_diameter_mm / 2.0) if has_hub else r_out
            flange_l = (L - spec.hub_length_mm) if has_hub else L

            radial_wall = min(r_out - r_bore, r_hub - r_bore) if has_hub else (r_out - r_bore)
            min_axial = min(flange_l, spec.hub_length_mm) if has_hub else L
            max_corner = max(0.0, min(radial_wall / 3.0, min_axial / 3.0) - 1e-4)

            ch = max(0.0, min(float(spec.chamfer_mm or 0.0), max_corner)) if max_corner > 0.01 else 0.0
            bf_r = (
                max(0.0, min(float(spec.bore_fillet_mm or 0.0), max_corner))
                if (spec.bore_diameter_mm > 0.1 and max_corner > 0.01)
                else 0.0
            )
            bc = ch if (spec.bore_diameter_mm > 0.1 and bf_r <= 0.01) else 0.0

            sf_r = 0.0
            ch_step = ch
            if has_hub:
                step_drop = abs(r_out - r_hub)
                if float(spec.step_fillet_mm or 0.0) > 0.01:
                    sf_limit = max(0.0, min(step_drop / 2.5, flange_l / 3.0, spec.hub_length_mm / 3.0) - 1e-4)
                    sf_r = max(0.0, min(float(spec.step_fillet_mm), sf_limit))
                ch_step = min(ch, max(0.0, step_drop * 0.85 - sf_r))

            k45 = 1.0 - math.sqrt(0.5)  # 1 - cos(45°) ≈ 0.29289

            def _line(p1: Tuple[float, float], p2: Tuple[float, float]) -> None:
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                    sm.CreateLine(p1[0] / 1000.0, p1[1] / 1000.0, 0.0, p2[0] / 1000.0, p2[1] / 1000.0, 0.0)

            def _arc3(p1: Tuple[float, float], p2: Tuple[float, float], pm: Tuple[float, float]) -> None:
                sm.Create3PointArc(
                    p1[0] / 1000.0, p1[1] / 1000.0, 0.0,
                    p2[0] / 1000.0, p2[1] / 1000.0, 0.0,
                    pm[0] / 1000.0, pm[1] / 1000.0, 0.0,
                )

            # Build closed non-self-intersecting revolved profile (lines + 3-point arcs)
            # 1) Left bore corner
            if bf_r > 0.01:
                p_start = (bf_r, r_bore)
                cur = (0.0, r_bore + bf_r)
                _arc3(p_start, cur, (bf_r * k45, r_bore + bf_r * k45))
            elif bc > 0.01:
                p_start = (bc, r_bore)
                cur = (0.0, r_bore + bc)
                _line(p_start, cur)
            else:
                p_start = (0.0, r_bore)
                cur = p_start

            # 2) Left vertical face & top-left outer corner
            if ch > 0.01:
                nxt = (0.0, r_out - ch)
                _line(cur, nxt)
                cur = (ch, r_out)
                _line(nxt, cur)
            else:
                nxt = (0.0, r_out)
                _line(cur, nxt)
                cur = nxt

            # 3) Outer cylindrical profile (single or stepped hub)
            if has_hub:
                if r_out > r_hub:
                    if ch_step > 0.01:
                        nxt = (flange_l - ch_step, r_out)
                        _line(cur, nxt)
                        cur = (flange_l, r_out - ch_step)
                        _line(nxt, cur)
                    else:
                        nxt = (flange_l, r_out)
                        _line(cur, nxt)
                        cur = nxt

                    if sf_r > 0.01:
                        nxt = (flange_l, r_hub + sf_r)
                        _line(cur, nxt)
                        cur = (flange_l + sf_r, r_hub)
                        _arc3(nxt, cur, (flange_l + sf_r * k45, r_hub + sf_r * k45))
                    else:
                        nxt = (flange_l, r_hub)
                        _line(cur, nxt)
                        cur = nxt
                else:
                    if sf_r > 0.01:
                        nxt = (flange_l - sf_r, r_out)
                        _line(cur, nxt)
                        cur = (flange_l, r_out + sf_r)
                        _arc3(nxt, cur, (flange_l - sf_r * k45, r_out + sf_r * k45))
                    else:
                        nxt = (flange_l, r_out)
                        _line(cur, nxt)
                        cur = nxt

                    if ch_step > 0.01:
                        nxt = (flange_l, r_hub - ch_step)
                        _line(cur, nxt)
                        cur = (flange_l + ch_step, r_hub)
                        _line(nxt, cur)
                    else:
                        nxt = (flange_l, r_hub)
                        _line(cur, nxt)
                        cur = nxt

            # 4) Right outer corner
            r_end_outer = r_hub if has_hub else r_out
            if ch > 0.01:
                nxt = (L - ch, r_end_outer)
                _line(cur, nxt)
                cur = (L, r_end_outer - ch)
                _line(nxt, cur)
            else:
                nxt = (L, r_end_outer)
                _line(cur, nxt)
                cur = nxt

            # 5) Right vertical face & right bore corner
            if bf_r > 0.01:
                nxt = (L, r_bore + bf_r)
                _line(cur, nxt)
                cur = (L - bf_r, r_bore)
                _arc3(nxt, cur, (L - bf_r * k45, r_bore + bf_r * k45))
            elif bc > 0.01:
                nxt = (L, r_bore + bc)
                _line(cur, nxt)
                cur = (L - bc, r_bore)
                _line(nxt, cur)
            else:
                nxt = (L, r_bore)
                _line(cur, nxt)
                cur = nxt

            # 6) Close bore/axis bottom segment
            _line(cur, p_start)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (L + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "套筒/法兰旋转建模失败"
            rev.Name = f"回转主体_Ø{spec.outer_diameter_mm:g}"
            detail_tags = []
            if ch > 0.01:
                detail_tags.append(f"C{ch:g}")
            if bf_r > 0.01:
                detail_tags.append(f"内孔R{bf_r:g}")
            if sf_r > 0.01:
                detail_tags.append(f"台阶R{sf_r:g}")
            tag_str = f" [{', '.join(detail_tags)}]" if detail_tags else ""
            logs.append(f"创建套筒/法兰主体: 外径 Ø{spec.outer_diameter_mm:g}, 孔 Ø{spec.bore_diameter_mm:g}, 长 {L:g} mm{tag_str}")

            if spec.bolt_hole_count > 0 and spec.bolt_circle_diameter_mm > 0 and spec.bolt_hole_diameter_mm > 0:
                assert self._select_plane(doc, "right")
                sm.InsertSketch(True)
                pcd_r = spec.bolt_circle_diameter_mm / 2.0
                hr = spec.bolt_hole_diameter_mm / 2.0
                for k in range(spec.bolt_hole_count):
                    ang = 2.0 * math.pi * k / spec.bolt_hole_count
                    sm.CreateCircleByRadius(
                        (pcd_r * math.cos(ang)) / 1000.0,
                        (pcd_r * math.sin(ang)) / 1000.0,
                        0.0,
                        hr / 1000.0,
                    )
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_b = self._extrude_cut_through_all(doc, sk2)
                if cut_b:
                    cut_b.Name = f"均布孔_{spec.bolt_hole_count}xØ{spec.bolt_hole_diameter_mm:g}"
                logs.append(f"切除法兰均布孔 {spec.bolt_hole_count}×Ø{spec.bolt_hole_diameter_mm:g} (PCD Ø{spec.bolt_circle_diameter_mm:g})")
        finally:
            sm.AddToDB = False

    def _build_profile_tube(self, doc, spec: ProfileTubeSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "right")
            sm.InsertSketch(True)
            W, H, t = spec.width_mm, spec.height_mm, spec.wall_thickness_mm
            if spec.profile_type == "round_pipe":
                sm.CreateCircleByRadius(0.0, 0.0, 0.0, (W / 2.0) / 1000.0)
                if W / 2.0 - t > 0.5:
                    sm.CreateCircleByRadius(0.0, 0.0, 0.0, (W / 2.0 - t) / 1000.0)
            elif spec.profile_type == "channel":
                pts = [
                    (-W / 2, -H / 2), (W / 2, -H / 2), (W / 2, -H / 2 + t),
                    (-W / 2 + t, -H / 2 + t), (-W / 2 + t, H / 2 - t),
                    (W / 2, H / 2 - t), (W / 2, H / 2), (-W / 2, H / 2),
                ]
                for i in range(len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % len(pts)]
                    sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            else:  # square_tube / rect_tube
                sm.CreateCornerRectangle(-W / 2000.0, -H / 2000.0, 0.0, W / 2000.0, H / 2000.0, 0.0)
                if W - 2 * t > 1.0 and H - 2 * t > 1.0:
                    sm.CreateCornerRectangle(-(W / 2 - t) / 1000.0, -(H / 2 - t) / 1000.0, 0.0, (W / 2 - t) / 1000.0, (H / 2 - t) / 1000.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            boss = self._extrude_boss(doc, sk1, spec.length_mm, mid_plane=True)
            assert boss is not None, "型材拉伸失败"
            boss.Name = f"型材_{W:g}x{H:g}x{t:g}_L{spec.length_mm:g}"
            logs.append(f"创建型材: {spec.profile_type} {W:g}×{H:g}×{t:g}, 长 {spec.length_mm:g} mm")

            if spec.holes:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for h in spec.holes:
                    hx = h.x_mm - spec.length_mm / 2.0
                    hy = h.y_mm - H / 2.0
                    sm.CreateCircleByRadius(hx / 1000.0, hy / 1000.0, 0.0, (h.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_h = self._extrude_cut_through_all(doc, sk2)
                if cut_h:
                    cut_h.Name = f"型材孔_{len(spec.holes)}处"
                logs.append(f"切除型材安装孔 {len(spec.holes)} 个")
        finally:
            sm.AddToDB = False

    def _import_dxf_sketch(
        self,
        doc,
        dxf_path: str,
        plane: str = "front",
        offset_xy_mm: Tuple[float, float] = (0.0, 0.0),
        bbox_filter_mm: Optional[Tuple[float, float, float, float]] = None,
        layer_include: Optional[List[str]] = None,
        spline_tol_mm: float = 0.12,
        scale: float = 1.0,
        exclude_frame_inserts: bool = True,
    ) -> str:
        """
        Import 2D vector entities (SPLINE / LINE / ARC / CIRCLE / LWPOLYLINE / ELLIPSE) from a DXF
        (or AutoCAD-converted DWG) directly into a native SolidWorks 2016–2026 sketch on `plane` (in meters).
        Preserves exact NURBS SPLINE curves via `sm.CreateSpline2` with zero popup dialogs!
        """
        import ezdxf
        from ezdxf import bbox as ezdxf_bbox
        from ezdxf import recover as ezdxf_recover

        try:
            dxf_doc = ezdxf.readfile(dxf_path)
        except Exception:
            dxf_doc, _ = ezdxf_recover.readfile(dxf_path)

        msp = dxf_doc.modelspace()
        total_ext = None
        if exclude_frame_inserts:
            try:
                total_ext = ezdxf_bbox.extents(msp, fast=True)
            except Exception:
                total_ext = None
        ox, oy = offset_xy_mm
        inc_layers = {s.lower() for s in layer_include} if layer_include else None

        def _in_box(x: float, y: float) -> bool:
            if not bbox_filter_mm:
                return True
            x0, y0, x1, y1 = bbox_filter_mm
            return (x0 - 1e-3) <= x <= (x1 + 1e-3) and (y0 - 1e-3) <= y <= (y1 + 1e-3)

        def _tx(x: float, y: float) -> Tuple[float, float]:
            return ((x + ox) * scale / 1000.0, (y + oy) * scale / 1000.0)

        sm = doc.SketchManager
        prev_db = sm.AddToDB
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, plane), f"无法选中基准面: {plane}"
            sm.InsertSketch(True)

            def _emit_entity(ent):
                et = ent.dxftype()
                if inc_layers is not None:
                    lyr = str(getattr(ent.dxf, "layer", "") or "").lower()
                    if lyr not in inc_layers:
                        return
                if et == "LINE":
                    s, e = ent.dxf.start, ent.dxf.end
                    if not (_in_box(s.x, s.y) and _in_box(e.x, e.y)):
                        return
                    x1, y1 = _tx(s.x, s.y)
                    x2, y2 = _tx(e.x, e.y)
                    if math.hypot(x2 - x1, y2 - y1) > 1e-6:
                        sm.CreateLine(x1, y1, 0.0, x2, y2, 0.0)
                elif et == "CIRCLE":
                    c = ent.dxf.center
                    r = float(ent.dxf.radius)
                    if not _in_box(c.x, c.y):
                        return
                    cx, cy = _tx(c.x, c.y)
                    sm.CreateCircleByRadius(cx, cy, 0.0, r * scale / 1000.0)
                elif et == "ARC":
                    c = ent.dxf.center
                    r = float(ent.dxf.radius)
                    a1 = math.radians(float(ent.dxf.start_angle))
                    a2 = math.radians(float(ent.dxf.end_angle))
                    sweep = (a2 - a1) % (2.0 * math.pi)
                    if sweep < 1e-6:
                        return
                    am = a1 + sweep / 2.0
                    p1 = (c.x + r * math.cos(a1), c.y + r * math.sin(a1))
                    p2 = (c.x + r * math.cos(a2), c.y + r * math.sin(a2))
                    pm = (c.x + r * math.cos(am), c.y + r * math.sin(am))
                    if not (_in_box(*p1) and _in_box(*p2)):
                        return
                    x1, y1 = _tx(*p1)
                    x2, y2 = _tx(*p2)
                    xm, ym = _tx(*pm)
                    sm.Create3PointArc(x1, y1, 0.0, x2, y2, 0.0, xm, ym, 0.0)
                elif et in ("SPLINE", "ELLIPSE"):
                    pts = list(ent.flattening(max(0.03, float(spline_tol_mm))))
                    if len(pts) < 2:
                        return
                    if bbox_filter_mm and not all(_in_box(p.x, p.y) for p in pts[:: max(1, len(pts) // 8)]):
                        return
                    flat = []
                    for p in pts:
                        px, py = _tx(p.x, p.y)
                        flat.extend([px, py, 0.0])
                    var_pts = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat)
                    sm.CreateSpline2(var_pts, True)
                elif et in ("LWPOLYLINE", "POLYLINE"):
                    try:
                        for sub in ent.virtual_entities():
                            _emit_entity(sub)
                    except Exception:
                        pass

            for e in msp:
                if e.dxftype() in ("TEXT", "MTEXT", "DIMENSION", "HATCH", "LEADER", "MLEADER", "POINT"):
                    continue
                if exclude_frame_inserts:
                    if str(getattr(e.dxf, "layer", "") or "").strip().upper() == "AM_11":
                        continue
                    if e.dxftype() == "INSERT" and _is_frame_insert(e, total_ext):
                        continue
                if e.dxftype() == "INSERT":
                    try:
                        for sub in e.virtual_entities():
                            _emit_entity(sub)
                    except Exception:
                        pass
                else:
                    _emit_entity(e)

            sm.InsertSketch(True)
            sk = self._find_last_sketch(doc)
            assert sk, "DXF/样条草图导入后未找到有效草图特征。"
            return sk
        finally:
            sm.AddToDB = prev_db

    def _run_custom_script(self, doc, code: str, logs: List[str], source_dxf_path: str = ""):
        _validate_custom_script_ast(code)
        if not self._in_build:
            self._active_logs = logs
            self._failed_boss_count = 0
            self._failed_cut_count = 0
            self._failed_feature_details = []

        def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "math" and level == 0:
                return math
            raise ImportError(f"自定义脚本禁止导入模块: {name}")

        def _select_plane_helper(d, names):
            seq = [names] if isinstance(names, str) else list(names)
            lowered = [str(n).lower() for n in seq]
            if any("top" in n or "上" in n for n in lowered):
                return self._select_plane(d, "top")
            if any("right" in n or "右" in n for n in lowered):
                return self._select_plane(d, "right")
            return self._select_plane(d, "front")

        safe_builtins = {
            "abs": abs,
            "all": all,
            "any": any,
            "bool": bool,
            "dict": dict,
            "enumerate": enumerate,
            "float": float,
            "int": int,
            "isinstance": isinstance,
            "len": len,
            "list": list,
            "map": map,
            "max": max,
            "min": min,
            "pow": pow,
            "range": range,
            "reversed": reversed,
            "round": round,
            "set": set,
            "sorted": sorted,
            "str": str,
            "sum": sum,
            "tuple": tuple,
            "zip": zip,
            "Exception": Exception,
            "RuntimeError": RuntimeError,
            "ValueError": ValueError,
            "AssertionError": AssertionError,
            "TypeError": TypeError,
            "ZeroDivisionError": ZeroDivisionError,
            "KeyError": KeyError,
            "IndexError": IndexError,
            "print": lambda *a, **kw: logs.append(" ".join(str(x) for x in a)),
            "__import__": _safe_import,
        }

        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            env = {
                "__builtins__": safe_builtins,
                "sw": self.sw,
                "doc": doc,
                "sm": sm,
                "fm": doc.FeatureManager,
                "empty": self._empty,
                "math": math,
                "VARIANT": win32com.client.VARIANT,
                "VT_ARRAY": pythoncom.VT_ARRAY,
                "VT_DISPATCH": pythoncom.VT_DISPATCH,
                "VT_R8": pythoncom.VT_R8,
                "VT_I4": pythoncom.VT_I4,
                "VT_BSTR": pythoncom.VT_BSTR,
                "VT_BYREF": pythoncom.VT_BYREF,
                "make_variant": lambda vt, val: win32com.client.VARIANT(vt, val),
                "unwrap": unwrap,
                "source_dxf_path": source_dxf_path,
                "import_dxf_sketch": lambda d, path=source_dxf_path, plane="front", **kw: self._import_dxf_sketch(d, path, plane=plane, **kw),
                "select_plane": _select_plane_helper,
                "find_last_sketch": self._find_last_sketch,
                "extrude_boss": self._extrude_boss,
                "extrude_cut_through_all": self._extrude_cut_through_all,
                "extrude_cut_blind": self._extrude_cut_blind,
                "revolve_boss": self._revolve_boss,
            }
            exec(code, env)
            logs.append("自定义 SolidWorks 建模脚本执行完成")
            unconsumed = self._count_unconsumed_sketches(doc)
            if unconsumed > 0:
                logs.append(
                    f"警告：检测到 {unconsumed} 个未消耗草图（可能有切除/拉伸未切入实体）"
                )
        finally:
            sm.AddToDB = False

    # ------------------------------------------------------------------
    # GB Engineering Drawing Generation
    # ------------------------------------------------------------------
    def _m2s(self, view, x_mm: float, y_mm: float, z_mm: float) -> Tuple[float, float]:
        mt = unwrap(view.ModelToViewTransform)
        d = mt.ArrayData
        x, y, z = x_mm / 1000.0, y_mm / 1000.0, z_mm / 1000.0
        s = d[12]
        return (
            float(s * (x * d[0] + y * d[3] + z * d[6]) + d[9]),
            float(s * (x * d[1] + y * d[4] + z * d[7]) + d[10]),
        )

    def _add_note(self, drw, text: str, x_mm: float, y_mm: float, font_mm: float = 3.5):
        drw.ClearSelection2(True)
        safe_text = sanitize_sw_note_text(text)
        note = drw.InsertNote(safe_text)
        if note:
            ann = unwrap(note.GetAnnotation)
            if ann:
                ann.SetPosition2(x_mm / 1000.0, y_mm / 1000.0, 0.0)
                tf = ann.GetTextFormat(0)
                if tf:
                    tf.CharHeight = font_mm / 1000.0
                    ann.SetTextFormat(0, False, tf)
        return note

    @staticmethod
    def _is_bogus_angular_display_dim(dd) -> bool:
        """Return True if a SolidWorks IDisplayDimension resolved as an angular dimension."""
        # 1. IDisplayDimension.Type2 (preferred) / obsolete GetType -> swDimensionType_e.swAngularDimension (3)
        for attr_name in ("Type2", "GetType"):
            try:
                raw = getattr(dd, attr_name, None)
                if raw is not None:
                    dd_type = unwrap(raw)
                    if isinstance(dd_type, int) and not isinstance(dd_type, bool) and dd_type == 3:
                        return True
            except Exception:
                pass
        # 2. IDimension.GetType -> swDimensionParamType_e.swDimensionParamTypeDoubleAngular (1)
        try:
            dim_obj = dd.GetDimension2(0)
            if dim_obj is not None:
                dim_type = unwrap(dim_obj.GetType)
                if isinstance(dim_type, int) and not isinstance(dim_type, bool) and dim_type == 1:
                    return True
        except Exception:
            pass
        # 3. Valid IDisplayDimension.GetText parts (1=prefix, 2=suffix; 0 only as guarded fallback)
        for part_id in (1, 2, 0):
            try:
                disp_txt = dd.GetText(part_id)
                if isinstance(disp_txt, str) and "°" in disp_txt:
                    return True
            except Exception:
                pass
        return False

    @staticmethod
    def _hide_sketches(doc) -> None:
        """Hide sketch display globally (swViewSketches = 198) so faint sketch lines never pollute renders/drawings."""
        try:
            doc.SetUserPreferenceToggle(_SW_VIEW_SKETCHES, False)
        except Exception as exc:
            logger.debug("SetUserPreferenceToggle(%d, False) skipped: %s", _SW_VIEW_SKETCHES, exc)

    @staticmethod
    def _safe_call_zero_arg(raw):
        """Unwrap a 0-arg COM getter/method, also invoking Python mocks that synthesize `_oleobj_`."""
        if callable(raw):
            d = getattr(raw, "__dict__", None)
            if not (isinstance(d, dict) and "_oleobj_" in d):
                return raw()
        return raw

    @classmethod
    def _read_feature_type_name(cls, feat) -> str:
        for attr in ("GetTypeName2", "GetTypeName"):
            raw = getattr(feat, attr, None)
            if raw is None:
                continue
            try:
                val = cls._safe_call_zero_arg(raw)
            except Exception:
                continue
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    @classmethod
    def _read_feature_name(cls, feat) -> str:
        raw = getattr(feat, "Name", None)
        if raw is None:
            return ""
        try:
            val = cls._safe_call_zero_arg(raw)
        except Exception:
            return ""
        return val.strip() if isinstance(val, str) else ""

    def _count_unconsumed_sketches(self, doc, max_iters: int = 500) -> int:
        """Count top-level ProfileFeature sketches that are not absorbed/consumed under a solid feature."""
        if doc is None:
            return 0
        try:
            first_raw = getattr(doc, "FirstFeature", None)
            f = unwrap(first_raw) if first_raw is not None else None
        except Exception:
            return 0

        visited: Set[int] = set()
        sketches: List[Tuple[object, str]] = []
        consumed_ids: Set[int] = set()
        consumed_names: Set[str] = set()

        def _mark_consumed(child_feat) -> None:
            if child_feat is None:
                return
            consumed_ids.add(id(child_feat))
            cname = self._read_feature_name(child_feat)
            if cname:
                consumed_names.add(cname)

        iters = 0
        while f is not None and iters < max_iters:
            fid = id(f)
            if fid in visited:
                break
            visited.add(fid)
            iters += 1

            ft = self._read_feature_type_name(f)
            fname = self._read_feature_name(f)
            if ft == "ProfileFeature":
                sketches.append((f, fname))
            elif ft and ft not in _NON_SOLID_FEATURE_TYPES:
                # Check GetChildren() (real SW COM and list/tuple mocks)
                gc_attr = getattr(f, "GetChildren", None)
                if gc_attr is not None:
                    try:
                        children = self._safe_call_zero_arg(gc_attr)
                    except Exception:
                        children = None
                    if isinstance(children, (list, tuple)):
                        for ch in children:
                            if ch is not None and self._read_feature_type_name(ch) in ("ProfileFeature", ""):
                                _mark_consumed(ch)
                # Check GetFirstSubFeature -> GetNextSubFeature chain
                sub_attr = getattr(f, "GetFirstSubFeature", None)
                if sub_attr is not None:
                    try:
                        sub = unwrap(sub_attr)
                    except Exception:
                        sub = None
                    sub_visited: Set[int] = set()
                    sub_iters = 0
                    while sub is not None and sub_iters < 100:
                        if id(sub) in sub_visited:
                            break
                        sub_visited.add(id(sub))
                        sub_iters += 1
                        sub_t = self._read_feature_type_name(sub)
                        if not sub_t:
                            break
                        if sub_t == "ProfileFeature":
                            _mark_consumed(sub)
                        nxt_sub_attr = getattr(sub, "GetNextSubFeature", None)
                        if nxt_sub_attr is None:
                            break
                        try:
                            sub = unwrap(nxt_sub_attr)
                        except Exception:
                            break

            nxt_attr = getattr(f, "GetNextFeature", None)
            if nxt_attr is None:
                break
            try:
                f = unwrap(nxt_attr)
            except Exception:
                break

        unconsumed = 0
        for sk_obj, sk_name in sketches:
            if id(sk_obj) in consumed_ids or (sk_name and sk_name in consumed_names):
                continue
            owner_attr = getattr(sk_obj, "GetOwnerFeature", None)
            if owner_attr is not None:
                try:
                    owner = unwrap(owner_attr)
                except Exception:
                    owner = None
                if owner is not None and owner is not sk_obj:
                    owner_t = self._read_feature_type_name(owner)
                    if owner_t and owner_t != "ProfileFeature" and owner_t not in _NON_SOLID_FEATURE_TYPES:
                        continue
            unconsumed += 1
        return unconsumed

    def _collect_unconsumed_sketch_features(self, doc, max_iters: int = 500) -> List[object]:
        """Return top-level ProfileFeature objects not consumed under a solid feature."""
        if doc is None:
            return []
        try:
            first_raw = getattr(doc, "FirstFeature", None)
            f = unwrap(first_raw) if first_raw is not None else None
        except Exception:
            return []

        visited: Set[int] = set()
        sketches: List[Tuple[object, str]] = []
        consumed_ids: Set[int] = set()
        consumed_names: Set[str] = set()

        def _mark_consumed(child_feat) -> None:
            if child_feat is None:
                return
            consumed_ids.add(id(child_feat))
            cname = self._read_feature_name(child_feat)
            if cname:
                consumed_names.add(cname)

        iters = 0
        while f is not None and iters < max_iters:
            fid = id(f)
            if fid in visited:
                break
            visited.add(fid)
            iters += 1
            ft = self._read_feature_type_name(f)
            if ft == "ProfileFeature":
                sketches.append((f, self._read_feature_name(f)))
            elif ft and ft not in _NON_SOLID_FEATURE_TYPES:
                gc_attr = getattr(f, "GetChildren", None)
                if gc_attr is not None:
                    try:
                        children = self._safe_call_zero_arg(gc_attr)
                    except Exception:
                        children = None
                    if isinstance(children, (list, tuple)):
                        for ch in children:
                            if ch is not None and self._read_feature_type_name(ch) in ("ProfileFeature", ""):
                                _mark_consumed(ch)
                sub_attr = getattr(f, "GetFirstSubFeature", None)
                if sub_attr is not None:
                    try:
                        sub = unwrap(sub_attr)
                    except Exception:
                        sub = None
                    sub_visited: Set[int] = set()
                    sub_iters = 0
                    while sub is not None and sub_iters < 100:
                        if id(sub) in sub_visited:
                            break
                        sub_visited.add(id(sub))
                        sub_iters += 1
                        sub_t = self._read_feature_type_name(sub)
                        if not sub_t:
                            break
                        if sub_t == "ProfileFeature":
                            _mark_consumed(sub)
                        nxt_sub_attr = getattr(sub, "GetNextSubFeature", None)
                        if nxt_sub_attr is None:
                            break
                        try:
                            sub = unwrap(nxt_sub_attr)
                        except Exception:
                            break
            nxt_attr = getattr(f, "GetNextFeature", None)
            if nxt_attr is None:
                break
            try:
                f = unwrap(nxt_attr)
            except Exception:
                break

        out: List[object] = []
        for sk_obj, sk_name in sketches:
            if id(sk_obj) in consumed_ids or (sk_name and sk_name in consumed_names):
                continue
            owner_attr = getattr(sk_obj, "GetOwnerFeature", None)
            if owner_attr is not None:
                try:
                    owner = unwrap(owner_attr)
                except Exception:
                    owner = None
                if owner is not None and owner is not sk_obj:
                    owner_t = self._read_feature_type_name(owner)
                    if owner_t and owner_t != "ProfileFeature" and owner_t not in _NON_SOLID_FEATURE_TYPES:
                        continue
            out.append(sk_obj)
        return out

    def _hide_unconsumed_sketches(self, doc, max_iters: int = 500) -> int:
        """Blank each unconsumed ProfileFeature sketch so orphan sketches do not clutter renders."""
        if doc is None:
            return 0
        hidden = 0
        for sk_obj in self._collect_unconsumed_sketch_features(doc, max_iters=max_iters):
            try:
                doc.ClearSelection2(True)
            except Exception:
                pass
            selected = False
            sel2 = getattr(sk_obj, "Select2", None)
            if callable(sel2):
                try:
                    selected = bool(sel2(False, 0))
                except Exception:
                    selected = False
            if not selected:
                sk_name = self._read_feature_name(sk_obj)
                if sk_name:
                    try:
                        selected = bool(
                            doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
                        )
                    except Exception:
                        selected = False
            if selected:
                try:
                    doc.BlankSketch()
                    hidden += 1
                except Exception as exc:
                    logger.debug("BlankSketch skipped: %s", exc)
        return hidden

    @staticmethod
    def _hide_reference_planes(doc) -> None:
        """Hide reference planes (toggle global visibility off + blank extra RefPlane features)."""
        try:
            doc.SetUserPreferenceToggle(199, False)
        except Exception as exc:
            logger.debug("SetUserPreferenceToggle(199, False) skipped: %s", exc)
        try:
            ref_count = 0
            f = unwrap(doc.FirstFeature)
            while f is not None:
                try:
                    if unwrap(f.GetTypeName2) == "RefPlane":
                        ref_count += 1
                        if ref_count > 3:
                            try:
                                if f.Select2(False, 0):
                                    doc.BlankRefGeom()
                            except Exception as exc:
                                logger.debug("BlankRefGeom skipped for RefPlane #%d: %s", ref_count, exc)
                except Exception:
                    pass
                f = unwrap(f.GetNextFeature)
            doc.ClearSelection2(True)
        except Exception as exc:
            logger.debug("_hide_reference_planes feature walk skipped: %s", exc)

    @staticmethod
    def _delete_display_dim(drw, dd) -> None:
        """Select a SolidWorks IDisplayDimension's annotation and delete it cleanly."""
        try:
            ann = unwrap(dd.GetAnnotation)
            if ann is not None:
                ann.Select3(False, None)
            drw.EditDelete()
        except Exception:
            try:
                drw.EditDelete()
            except Exception:
                pass

    @staticmethod
    def _coerce_finite_float(val: object) -> Optional[float]:
        """Safely unwrap a scalar or 1-element sequence into a finite float, ignoring mocks/bools."""
        if isinstance(val, (tuple, list)):
            if len(val) != 1:
                return None
            val = val[0]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        fval = float(val)
        return fval if math.isfinite(fval) else None

    @classmethod
    def _extract_display_dim_mm(cls, dd) -> Optional[float]:
        """Safely read a SolidWorks IDisplayDimension's linear value in mm, or None if unavailable."""
        try:
            dim = dd.GetDimension2(0)
        except Exception:
            return None
        if dim is None:
            return None
        val_m: Optional[float] = None
        try:
            raw_sv3 = dim.GetSystemValue3(1, None)
            val_m = cls._coerce_finite_float(raw_sv3)
        except Exception:
            val_m = None
        if val_m is None:
            try:
                raw_sv = unwrap(getattr(dim, "SystemValue", None))
                val_m = cls._coerce_finite_float(raw_sv)
            except Exception:
                val_m = None
        return (val_m * 1000.0) if val_m is not None else None

    def _add_dim_model(
        self,
        drw,
        view,
        p1_mm,
        p2_mm,
        txt_mm,
        e1_type="EDGE",
        e2_type="EDGE",
        prefix="",
        suffix="",
        override_text=None,
        expected_mm: Optional[float] = None,
        tol_mm: float = 0.35,
        allow_angular: bool = False,
    ):
        drw.ActivateView(view.Name)
        drw.ClearSelection2(True)
        s1 = self._m2s(view, *p1_mm)
        ok1 = drw.Extension.SelectByID2("", e1_type, s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        if not ok1 and e1_type == "EDGE":
            ok1 = drw.Extension.SelectByID2("", "SILHOUETTE", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        if not ok1 and e1_type == "EDGE":
            ok1 = drw.Extension.SelectByID2("", "", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        ok2 = True
        if p2_mm is not None:
            s2 = self._m2s(view, *p2_mm)
            ok2 = drw.Extension.SelectByID2("", e2_type, s2[0], s2[1], 0.0, True, 0, self._empty, 0)
            if not ok2 and e2_type == "EDGE":
                ok2 = drw.Extension.SelectByID2("", "SILHOUETTE", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
            if not ok2 and e2_type == "EDGE":
                ok2 = drw.Extension.SelectByID2("", "", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
        if not (ok1 and ok2):
            return None
        dd = drw.AddDimension2(txt_mm[0] / 1000.0, txt_mm[1] / 1000.0, 0.0)
        if dd:
            is_intentional_angular = (
                bool(allow_angular)
                or ("°" in str(override_text or ""))
                or any(tok in str(suffix or "") for tok in ("°", "'", "′"))
            )
            if (not is_intentional_angular) and self._is_bogus_angular_display_dim(dd):
                self._delete_display_dim(drw, dd)
                return None
            if expected_mm is not None:
                actual_mm = self._extract_display_dim_mm(dd)
                if actual_mm is not None and abs(actual_mm - expected_mm) > tol_mm:
                    self._delete_display_dim(drw, dd)
                    return None
            try:
                if override_text is not None:
                    dd.SetText(0, sanitize_sw_note_text(str(override_text)))
                else:
                    if prefix:
                        dd.SetText(1, sanitize_sw_note_text(prefix))
                    if suffix:
                        dd.SetText(2, sanitize_sw_note_text(suffix))
            except Exception:
                pass
            self._active_assoc_dim_count += 1
        return dd

    @staticmethod
    def _get_view_outline_mm(view) -> Optional[Tuple[float, float, float, float]]:
        """Safely query a SolidWorks IView.GetOutline bounding box in sheet mm: (xmin, ymin, xmax, ymax)."""
        if view is None:
            return None
        try:
            raw = unwrap(view.GetOutline)
        except Exception:
            return None
        if not isinstance(raw, (tuple, list)) or len(raw) < 4:
            return None
        coords: List[float] = []
        for item in raw[:4]:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                return None
            val = float(item)
            if not math.isfinite(val):
                return None
            coords.append(val * 1000.0)
        xmin, ymin, xmax, ymax = coords
        if xmax <= xmin or ymax <= ymin:
            return None
        return (xmin, ymin, xmax, ymax)

    def _add_centermark(self, drw, view, p_mm):
        drw.ActivateView(view.Name)
        drw.ClearSelection2(True)
        s = self._m2s(view, *p_mm)
        if drw.Extension.SelectByID2("", "EDGE", s[0], s[1], 0.0, False, 0, self._empty, 0):
            try:
                drw.InsertCenterMark3(0, False, False)
            except Exception:
                pass

    @staticmethod
    def _match_annotation_for_diameter(
        spec: BlueprintSpec,
        d_mm: float,
    ) -> Tuple[str, str]:
        """Match a measured circular diameter (mm) against spec.drawing_annotations.

        Returns `(thread_prefix, tolerance_or_suffix)` with empty strings if no clean match exists.
        """
        annotations = getattr(spec, "drawing_annotations", None) or []
        for item in annotations:
            val = getattr(item, "value_mm", None)
            if val is None:
                continue
            try:
                val_f = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(val_f) or abs(val_f - d_mm) > 0.25:
                continue
            tol = sanitize_sw_note_text(str(getattr(item, "tolerance", "") or "").strip())
            dim_type = str(getattr(item, "dim_type", "") or "").strip().lower()
            lbl = sanitize_sw_note_text(str(getattr(item, "label", "") or "").strip())
            thread_prefix = ""
            if dim_type == "thread" or re.match(r"^M\d", lbl, flags=re.IGNORECASE):
                m_thr = re.search(r"M\d+(?:\.\d+)?(?:\s*[xX×]\s*\d+(?:\.\d+)?)?", lbl)
                if m_thr:
                    thread_prefix = m_thr.group(0).replace("×", "x")
            return (thread_prefix, tol)
        return ("", "")

    @staticmethod
    def _extract_view_projection_matrix(view) -> Optional[Tuple[float, ...]]:
        """Read and validate the 13-element ArrayData of `view.ModelToViewTransform`.

        Returns None when the transform is missing, malformed, or has a degenerate view Z axis.
        """
        if view is None:
            return None
        try:
            mt_raw = getattr(view, "ModelToViewTransform", None)
            if mt_raw is None:
                return None
            mt = unwrap(mt_raw)
            if mt is None:
                return None
            data = getattr(mt, "ArrayData", None)
            if not isinstance(data, (tuple, list)) or len(data) < 13:
                return None
            vals = tuple(float(v) for v in data[:13])
        except (TypeError, ValueError, Exception):
            return None
        if not all(math.isfinite(v) for v in vals):
            return None
        view_z_norm = math.sqrt(vals[2] * vals[2] + vals[5] * vals[5] + vals[8] * vals[8])
        if view_z_norm <= 1e-6 or abs(vals[12]) <= 1e-9:
            return None
        return vals

    @staticmethod
    def _is_feature_already_dimmed(
        seen_features: List[Tuple[Tuple[int, int, int], float]],
        axis_bucket: Tuple[int, int, int],
        dia_mm: float,
    ) -> bool:
        for prev_axis, prev_d in seen_features:
            if prev_axis == axis_bucket and abs(prev_d - dia_mm) <= 0.15:
                return True
        return False

    def _select_view_entity(
        self,
        drw,
        view,
        ent,
        append: bool = False,
        fallback_pt_mm: Optional[Tuple[float, float]] = None,
    ) -> bool:
        """Select a drawing view entity preferring view.SelectEntity, then ent.Select4, then SelectByID2."""
        if view is not None:
            sel_fn = getattr(view, "SelectEntity", None)
            if callable(sel_fn):
                try:
                    res = sel_fn(ent, append)
                    if (isinstance(res, bool) and res) or (
                        isinstance(res, int) and not isinstance(res, bool) and res != 0
                    ):
                        return True
                except Exception as exc:
                    logger.debug("view.SelectEntity skipped: %s", exc)
        sel4 = getattr(ent, "Select4", None)
        if callable(sel4):
            try:
                if bool(sel4(append, None)):
                    return True
            except Exception as exc:
                logger.debug("ent.Select4 skipped: %s", exc)
        if fallback_pt_mm is not None and drw is not None:
            try:
                px_m = float(fallback_pt_mm[0]) / 1000.0
                py_m = float(fallback_pt_mm[1]) / 1000.0
                if bool(drw.Extension.SelectByID2("", "EDGE", px_m, py_m, 0.0, append, 0, self._empty, 0)):
                    return True
            except Exception as exc:
                logger.debug("SelectByID2 fallback skipped: %s", exc)
        return False

    def _dimension_visible_view_entities(
        self,
        drw,
        view,
        view_rect_mm: Tuple[float, float, float, float],
        allocator: _DimensionSlotAllocator,
        spec: BlueprintSpec,
        *,
        preferred_side: str = "top",
        max_groups: int = 8,
        max_centermarks: int = 6,
        seen_feature_keys: Optional[List[Tuple[Tuple[int, int, int], float]]] = None,
    ) -> Tuple[int, Set[float]]:
        """Create genuine SolidWorks associative dimensions & centermarks on face-on circular edges.

        Filters out edge-on circles using `ModelToViewTransform`, deduplicates near/far through-hole
        rims by projected `(sx_mm, sy_mm, d_mm)` keeping the front-most rim, and tracks distinct
        `(axis_bucket, d_mm)` features across views to prevent double-counting.

        Returns `(created_dim_count, dimensioned_diameters_mm)`.
        """
        if view is None or drw is None:
            return (0, set())
        m2v = self._extract_view_projection_matrix(view)
        if m2v is None:
            return (0, set())
        view_z_norm = math.sqrt(m2v[2] * m2v[2] + m2v[5] * m2v[5] + m2v[8] * m2v[8])
        scale_m2v = m2v[12]

        created = 0
        dimmed_dias: Set[float] = set()
        seen_ent_ids: Set[int] = set()
        # Deduplicate near/far rims of the same through-hole by projected (sx_mm, sy_mm, d_mm),
        # keeping the rim closest to the camera (largest zs_mm).
        rim_best: Dict[Tuple[float, float, float], Tuple[object, float, float, float, float, float, Tuple[int, int, int]]] = {}
        vxc = (view_rect_mm[0] + view_rect_mm[2]) / 2.0
        vyc = (view_rect_mm[1] + view_rect_mm[3]) / 2.0

        try:
            comps_raw = getattr(view, "GetVisibleComponents", None)
            comps = self._safe_call_zero_arg(comps_raw) if comps_raw is not None else None
            if not comps:
                return (0, set())
            for comp in comps:
                if comp is None:
                    continue
                ents_fn = getattr(view, "GetVisibleEntities2", None)
                if ents_fn is None:
                    continue
                ents = ents_fn(comp, 1)  # 1 = swViewEntityType_Edge
                if not ents:
                    continue
                for ent in ents:
                    if ent is None or id(ent) in seen_ent_ids:
                        continue
                    curve_raw = getattr(ent, "GetCurve", None)
                    if curve_raw is None:
                        continue
                    curve = self._safe_call_zero_arg(curve_raw)
                    if curve is None:
                        continue
                    is_circle_raw = getattr(curve, "IsCircle", None)
                    if is_circle_raw is None or not bool(self._safe_call_zero_arg(is_circle_raw)):
                        continue
                    params_raw = getattr(curve, "CircleParams", None)
                    if params_raw is None:
                        continue
                    params = self._safe_call_zero_arg(params_raw)
                    if not isinstance(params, (tuple, list)) or len(params) < 7:
                        continue
                    try:
                        cx_m, cy_m, cz_m = float(params[0]), float(params[1]), float(params[2])
                        ax, ay, az = float(params[3]), float(params[4]), float(params[5])
                        r_mm = float(params[6]) * 1000.0
                    except (TypeError, ValueError):
                        continue
                    if not all(math.isfinite(v) for v in (cx_m, cy_m, cz_m, ax, ay, az, r_mm)):
                        continue
                    axis_norm = math.sqrt(ax * ax + ay * ay + az * az)
                    if axis_norm <= 1e-6:
                        continue
                    vz = (ax * m2v[2] + ay * m2v[5] + az * m2v[8]) / (axis_norm * view_z_norm)
                    if abs(vz) <= 0.85:
                        continue
                    d_mm = round(2.0 * r_mm, 2)
                    if d_mm < 3.0:
                        continue
                    seen_ent_ids.add(id(ent))

                    sx_mm = (scale_m2v * (cx_m * m2v[0] + cy_m * m2v[3] + cz_m * m2v[6]) + m2v[9]) * 1000.0
                    sy_mm = (scale_m2v * (cx_m * m2v[1] + cy_m * m2v[4] + cz_m * m2v[7]) + m2v[10]) * 1000.0
                    zs_mm = (scale_m2v * (cx_m * m2v[2] + cy_m * m2v[5] + cz_m * m2v[8]) + m2v[11]) * 1000.0
                    dist = math.hypot(sx_mm - vxc, sy_mm - vyc)
                    axis_bucket = (
                        int(round(abs(ax) / axis_norm * 10.0)),
                        int(round(abs(ay) / axis_norm * 10.0)),
                        int(round(abs(az) / axis_norm * 10.0)),
                    )
                    rim_key = (round(sx_mm, 1), round(sy_mm, 1), round(d_mm, 1))
                    prev = rim_best.get(rim_key)
                    if prev is None or zs_mm > prev[4]:
                        rim_best[rim_key] = (ent, d_mm, sx_mm, sy_mm, zs_mm, dist, axis_bucket)
        except Exception as exc:
            logger.debug("_dimension_visible_view_entities entity scan skipped: %s", exc)
            return (0, set())

        if not rim_best:
            return (0, set())

        circles: List[Tuple[object, float, float, float, float, Tuple[int, int, int]]] = [
            (ent, d_mm, sx_mm, sy_mm, dist, axis_bucket)
            for ent, d_mm, sx_mm, sy_mm, _zs_mm, dist, axis_bucket in rim_best.values()
        ]

        # Group identical/concentric diameters within 0.15 mm (per axis bucket)
        groups: List[List[Tuple[object, float, float, float, float, Tuple[int, int, int]]]] = []
        for entry in circles:
            _ent, d_mm, _cx, _cy, _dist, ab = entry
            placed = False
            for grp in groups:
                if grp[0][5] == ab and abs(grp[0][1] - d_mm) <= 0.15:
                    grp.append(entry)
                    placed = True
                    break
            if not placed:
                groups.append([entry])

        # Filter out features already dimensioned on another view sharing the same axis bucket
        if seen_feature_keys is not None:
            groups = [
                grp
                for grp in groups
                if not self._is_feature_already_dimmed(
                    seen_feature_keys,
                    grp[0][5],
                    round(sum(x[1] for x in grp) / len(grp), 2),
                )
            ]
        if not groups:
            return (0, set())

        # Sort by engineering importance: largest distinct bores, medium holes, bolt hole patterns
        groups.sort(key=lambda g: (-round(sum(x[1] for x in g) / len(g), 2), -len(g)))
        selected_groups = groups[: max(1, int(max_groups))]

        view_name = getattr(view, "Name", "")
        if view_name:
            try:
                drw.ActivateView(view_name)
            except Exception as exc:
                logger.debug("ActivateView(%s) skipped: %s", view_name, exc)

        centermark_count = 0
        for grp in selected_groups:
            rep_d = round(sum(x[1] for x in grp) / len(grp), 2)
            grp_axis = grp[0][5]
            chosen_entry = max(grp, key=lambda x: x[4])
            chosen_ent = chosen_entry[0]
            sx_c_mm = chosen_entry[2]
            sy_c_mm = chosen_entry[3]
            rim_fallback_mm = (sx_c_mm + (rep_d / 2.0) * scale_m2v, sy_c_mm)
            try:
                drw.ClearSelection2(True)
                sel_ok = self._select_view_entity(
                    drw, view, chosen_ent, append=False, fallback_pt_mm=rim_fallback_mm
                )
            except Exception as exc:
                logger.debug("Entity selection failed for D=%g: %s", rep_d, exc)
                continue
            if not sel_ok:
                continue

            thread_prefix, matched_tol = self._match_annotation_for_diameter(spec, rep_d)
            count_prefix = f"{len(grp)}-" if len(grp) > 1 else ""
            sample_txt = f"{count_prefix}{thread_prefix or f'Φ{rep_d:g}'}{(' ' + matched_tol) if matched_tol else ''}"
            bw, bh = allocator.estimate_box(sample_txt, font_mm=3.0)
            ax, ay = allocator.allocate(
                view_rect_mm,
                preferred_side,
                bw,
                bh,
                gap_mm=6.0,
                lane_step_mm=7.0,
            )
            tx_m = (ax + bw / 2.0) / 1000.0
            ty_m = (ay - bh / 2.0) / 1000.0
            try:
                dd = drw.AddDimension2(tx_m, ty_m, 0.0)
            except Exception as exc:
                logger.debug("AddDimension2 failed for D=%g: %s", rep_d, exc)
                dd = None
            if dd is not None:
                if self._is_bogus_angular_display_dim(dd):
                    self._delete_display_dim(drw, dd)
                    continue
                try:
                    prefix_txt = f"{count_prefix}{thread_prefix} " if thread_prefix else count_prefix
                    if prefix_txt:
                        dd.SetText(1, sanitize_sw_note_text(prefix_txt))
                    if matched_tol:
                        dd.SetText(2, sanitize_sw_note_text(f" {matched_tol}"))
                except Exception as exc:
                    logger.debug("DisplayDimension.SetText skipped for D=%g: %s", rep_d, exc)
                self._active_assoc_dim_count += 1
                created += 1
                dimmed_dias.add(rep_d)
                if seen_feature_keys is not None:
                    seen_feature_keys.append((grp_axis, rep_d))

            if centermark_count < max_centermarks:
                try:
                    drw.ClearSelection2(True)
                    if self._select_view_entity(
                        drw, view, chosen_ent, append=False, fallback_pt_mm=rim_fallback_mm
                    ):
                        drw.InsertCenterMark3(0, False, False)
                        centermark_count += 1
                except Exception as exc:
                    logger.debug("InsertCenterMark3 skipped for D=%g: %s", rep_d, exc)

        return (created, dimmed_dias)

    @classmethod
    def _extract_edge_endpoints_m(cls, ent, curve) -> Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
        """Extract 3D start/end points (in meters) for a straight line edge."""
        sv_attr = getattr(ent, "GetStartVertex", None)
        ev_attr = getattr(ent, "GetEndVertex", None)
        if sv_attr is not None and ev_attr is not None:
            try:
                sv = cls._safe_call_zero_arg(sv_attr)
                ev = cls._safe_call_zero_arg(ev_attr)
                if sv is not None and ev is not None:
                    p1 = cls._safe_call_zero_arg(getattr(sv, "GetPoint", None))
                    p2 = cls._safe_call_zero_arg(getattr(ev, "GetPoint", None))
                    if (
                        isinstance(p1, (tuple, list))
                        and len(p1) >= 3
                        and isinstance(p2, (tuple, list))
                        and len(p2) >= 3
                    ):
                        pts = (
                            (float(p1[0]), float(p1[1]), float(p1[2])),
                            (float(p2[0]), float(p2[1]), float(p2[2])),
                        )
                        if all(math.isfinite(c) for p in pts for c in p):
                            return pts
            except Exception:
                pass
        cp_attr = getattr(ent, "GetCurveParams2", None)
        if cp_attr is not None:
            try:
                cp = cls._safe_call_zero_arg(cp_attr)
                if isinstance(cp, (tuple, list)) and len(cp) >= 6:
                    pts = (
                        (float(cp[0]), float(cp[1]), float(cp[2])),
                        (float(cp[3]), float(cp[4]), float(cp[5])),
                    )
                    if all(math.isfinite(c) for p in pts for c in p):
                        return pts
            except Exception:
                pass
        _ = curve
        return None

    def _dimension_visible_view_linear_edges(
        self,
        drw,
        view,
        view_rect_mm: Tuple[float, float, float, float],
        allocator: _DimensionSlotAllocator,
        spec: BlueprintSpec,
        *,
        seen_spans_mm: Optional[List[float]] = None,
    ) -> int:
        """Create overall horizontal/vertical associative linear dims from visible straight edges."""
        _ = spec
        if view is None or drw is None:
            return 0
        m2v = self._extract_view_projection_matrix(view)
        if m2v is None:
            return 0
        scale_m2v = m2v[12]

        def _proj(pt_m: Tuple[float, float, float]) -> Tuple[float, float]:
            x_m, y_m, z_m = pt_m
            sx = (scale_m2v * (x_m * m2v[0] + y_m * m2v[3] + z_m * m2v[6]) + m2v[9]) * 1000.0
            sy = (scale_m2v * (x_m * m2v[1] + y_m * m2v[4] + z_m * m2v[7]) + m2v[10]) * 1000.0
            return (sx, sy)

        vert_edges: List[Tuple[float, float, float, object]] = []
        horiz_edges: List[Tuple[float, float, float, object]] = []
        seen_ent_ids: Set[int] = set()

        try:
            comps_raw = getattr(view, "GetVisibleComponents", None)
            comps = self._safe_call_zero_arg(comps_raw) if comps_raw is not None else None
            if not comps:
                return 0
            for comp in comps:
                if comp is None:
                    continue
                ents_fn = getattr(view, "GetVisibleEntities2", None)
                if ents_fn is None:
                    continue
                ents = ents_fn(comp, 1)
                if not ents:
                    continue
                for ent in ents:
                    if ent is None or id(ent) in seen_ent_ids:
                        continue
                    curve_raw = getattr(ent, "GetCurve", None)
                    if curve_raw is None:
                        continue
                    curve = self._safe_call_zero_arg(curve_raw)
                    if curve is None:
                        continue
                    is_line_raw = getattr(curve, "IsLine", None)
                    if is_line_raw is None or not bool(self._safe_call_zero_arg(is_line_raw)):
                        continue
                    pts = self._extract_edge_endpoints_m(ent, curve)
                    if pts is None:
                        continue
                    seen_ent_ids.add(id(ent))
                    sx1, sy1 = _proj(pts[0])
                    sx2, sy2 = _proj(pts[1])
                    dx = abs(sx2 - sx1)
                    dy = abs(sy2 - sy1)
                    if dx <= 0.15 and dy >= 1.5:
                        vert_edges.append(((sx1 + sx2) * 0.5, (sy1 + sy2) * 0.5, dy, ent))
                    elif dy <= 0.15 and dx >= 1.5:
                        horiz_edges.append(((sy1 + sy2) * 0.5, (sx1 + sx2) * 0.5, dx, ent))
        except Exception as exc:
            logger.debug("_dimension_visible_view_linear_edges scan skipped: %s", exc)
            return 0

        if not vert_edges and not horiz_edges:
            return 0

        view_name = getattr(view, "Name", "")
        if view_name:
            try:
                drw.ActivateView(view_name)
            except Exception as exc:
                logger.debug("ActivateView(%s) skipped: %s", view_name, exc)

        spans_tracker = seen_spans_mm if seen_spans_mm is not None else []
        created = 0

        candidates: List[Tuple[str, float, Tuple[object, Tuple[float, float]], Tuple[object, Tuple[float, float]]]] = []
        if len(vert_edges) >= 2:
            left_e = min(vert_edges, key=lambda e: (e[0], -e[2]))
            right_e = max(vert_edges, key=lambda e: (e[0], e[2]))
            span_h = right_e[0] - left_e[0]
            if span_h >= 1.5:
                candidates.append(("bottom", span_h, (left_e[3], (left_e[0], left_e[1])), (right_e[3], (right_e[0], right_e[1]))))
        if len(horiz_edges) >= 2:
            bot_e = min(horiz_edges, key=lambda e: (e[0], -e[2]))
            top_e = max(horiz_edges, key=lambda e: (e[0], e[2]))
            span_v = top_e[0] - bot_e[0]
            if span_v >= 1.5:
                candidates.append(("left", span_v, (bot_e[3], (bot_e[1], bot_e[0])), (top_e[3], (top_e[1], top_e[0]))))

        for side, span_mm, (ent1, pt1), (ent2, pt2) in candidates:
            model_span_mm = span_mm / scale_m2v if scale_m2v > 1e-6 else span_mm
            if any(abs(prev - model_span_mm) <= 0.5 for prev in spans_tracker):
                continue
            try:
                drw.ClearSelection2(True)
                ok1 = self._select_view_entity(drw, view, ent1, append=False, fallback_pt_mm=pt1)
                ok2 = self._select_view_entity(drw, view, ent2, append=True, fallback_pt_mm=pt2) if ok1 else False
            except Exception as exc:
                logger.debug("Linear edge pair selection failed: %s", exc)
                continue
            if not (ok1 and ok2):
                continue
            bw, bh = allocator.estimate_box(f"{model_span_mm:g}", font_mm=3.0)
            ax, ay = allocator.allocate(
                view_rect_mm,
                side,
                bw,
                bh,
                gap_mm=8.0,
                lane_step_mm=7.0,
            )
            tx_m = (ax + bw / 2.0) / 1000.0
            ty_m = (ay - bh / 2.0) / 1000.0
            try:
                dd = drw.AddDimension2(tx_m, ty_m, 0.0)
            except Exception as exc:
                logger.debug("AddDimension2 linear failed for span=%g: %s", model_span_mm, exc)
                dd = None
            if dd is None:
                continue
            if self._is_bogus_angular_display_dim(dd):
                self._delete_display_dim(drw, dd)
                continue
            self._active_assoc_dim_count += 1
            created += 1
            spans_tracker.append(model_span_mm)

        return created

    def _create_gb_drawing(
        self,
        part_path: str,
        view_names: dict,
        spec: BlueprintSpec,
        drw_path: str,
        pdf_path: str,
        dwg_path: str,
        drw_png_path: str,
        logs: List[str],
    ):
        use_a3 = spec.recommended_sheet_size == "A3" or spec.category in ("v_pulley", "plate_with_holes")
        role = "a3" if use_a3 else "a4"
        configured_tpl = self.cfg.drawing_a3_template if use_a3 else self.cfg.drawing_a4_template
        tpl = self._resolve_template(configured_tpl, role, logs=logs)

        drw = self.sw.NewDocument(tpl, 0, 0, 0)
        assert drw is not None, f"无法打开工程图模板: {tpl}"
        drw_title = self._safe_get_doc_title(drw)
        self._active_assoc_dim_count = 0
        try:
            try:
                # swDetailingDimensionTrailingZero = 28, swRemoveTrailingZeroes = 2
                drw.Extension.SetUserPreferenceInteger(28, 0, 2)
            except Exception as exc:
                logger.debug("SetUserPreferenceInteger(28, 0, 2) skipped: %s", exc)
            sheet = unwrap(drw.GetCurrentSheet)
            sh_props = self._get_sheet_properties(sheet)
            sh_w_mm = sh_props[5] * 1000.0
            sh_h_mm = sh_props[6] * 1000.0
            is_landscape_a4 = (not use_a3) and (sh_w_mm >= 250.0)
            bottom_left_occupied = False
            custom_non_rev_outlines: Dict[str, Optional[Tuple[float, float, float, float]]] = {}
            view_plan: Optional[DrawingViewPlan] = getattr(spec, "drawing_views", None)
            tracked_views: Dict[str, object] = {}
            view_fallback_rects: Dict[str, Tuple[float, float, float, float]] = {}
            v_front = None
            v_right = None
            v_top = None
            v_end = None
            v_sec = None
            v_iso = None

            def _fallback_view_rect(cx_mm: float, cy_mm: float, half_w: float, half_h: float) -> Tuple[float, float, float, float]:
                hw = max(12.0, min(sh_w_mm * 0.24, half_w))
                hh = max(12.0, min(sh_h_mm * 0.24, half_h))
                return (cx_mm - hw, cy_mm - hh, cx_mm + hw, cy_mm + hh)

            num, den = parse_scale(spec.recommended_scale)
            scale_dec = num / den

            # Category-specialized views & annotations
            if spec.category == "v_pulley" and spec.v_pulley:
                vp = spec.v_pulley
                v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.61) / 1000.0, (sh_h_mm * 0.60) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_end:
                    v_end.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_sec = None
                if v_end:
                    drw.ActivateView(v_end.Name)
                    rad_m = (vp.outer_diameter_mm / 2.0 + 10.0) / 1000.0
                    drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                    v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.27) / 1000.0, (sh_h_mm * 0.60) / 1000.0, 0.0, "A", 0, None, 0.0)
                    if v_sec:
                        v_sec.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.87) / 1000.0, (sh_h_mm * 0.69) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.5, scale_dec * 0.45)
                    self._set_view_display_mode(v_iso, False, 3, False, True, False)

                _ = unwrap(drw.EditRebuild3)

                if v_sec:
                    p_hub = self._m2s(v_sec, 0, vp.hub_diameter_mm / 2.0, 0)
                    p_rim = self._m2s(v_sec, vp.total_width_mm, vp.outer_diameter_mm / 2.0, 0)
                    x_min = min(p_hub[0], p_rim[0]) * 1000.0
                    x_max = max(p_hub[0], p_rim[0]) * 1000.0
                    xc = (x_min + x_max) / 2.0
                    yc = self._m2s(v_sec, vp.total_width_mm / 2.0, 0, 0)[1] * 1000.0
                    r_out_s = (vp.outer_diameter_mm / 2.0) * scale_dec
                    y_top, y_bot = yc + r_out_s, yc - r_out_s

                    # Bore axis centerline
                    drw.ActivateView(v_sec.Name)
                    s1 = self._m2s(v_sec, vp.total_width_mm / 2.0, vp.bore_diameter_mm / 2.0, 0)
                    s2 = self._m2s(v_sec, vp.total_width_mm / 2.0, -vp.bore_diameter_mm / 2.0, 0)
                    drw.ClearSelection2(True)
                    drw.Extension.SelectByID2("", "EDGE", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
                    drw.Extension.SelectByID2("", "EDGE", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
                    try:
                        drw.InsertCenterLine2()
                    except Exception:
                        pass

                    # Lift A-A label clear of top dimensions
                    try:
                        for n in unwrap(v_sec.GetNotes) or []:
                            if "A" in str(unwrap(n.GetText)):
                                unwrap(n.GetAnnotation).SetPosition2(xc / 1000.0, (y_top + 36) / 1000.0, 0.0)
                    except Exception:
                        pass

                    # Axial & radial dimensions
                    rim_x0 = (vp.total_width_mm - vp.rim_width_mm) if vp.hub_side == "left" else 0.0
                    rim_x1 = vp.total_width_mm if vp.hub_side in ("left", "none") else vp.rim_width_mm
                    self._add_dim_model(drw, v_sec, (rim_x0, -vp.root_diameter_mm * 0.4, 0), (rim_x1, -vp.root_diameter_mm * 0.4, 0), (xc, y_bot - 12))
                    self._add_dim_model(drw, v_sec, (0, -vp.hub_diameter_mm * 0.35, 0), (vp.total_width_mm, -vp.hub_diameter_mm * 0.45, 0), (xc, y_bot - 24))
                    self._add_dim_model(drw, v_sec, (rim_x1 - 3, vp.outer_diameter_mm / 2.0, 0), (rim_x1 - 3, -vp.outer_diameter_mm / 2.0, 0), (x_max + 28, yc), prefix="<MOD-DIAM>")
                    g_last = rim_x1 - vp.right_groove_offset_mm
                    self._add_dim_model(drw, v_sec, (g_last, vp.root_diameter_mm / 2.0, 0), (g_last, -vp.root_diameter_mm / 2.0, 0), (x_max + 14, yc), prefix="<MOD-DIAM>")
                    if vp.hub_diameter_mm > vp.bore_diameter_mm:
                        hx_probe = (rim_x0 / 2.0) if rim_x0 > 1 else (vp.total_width_mm - 2)
                        self._add_dim_model(drw, v_sec, (hx_probe, vp.hub_diameter_mm / 2.0, 0), (hx_probe, -vp.hub_diameter_mm / 2.0, 0), (x_min - 22, yc), prefix="<MOD-DIAM>")

                    # Groove pitch & angle
                    half_ang = math.radians(vp.groove_angle_deg / 2.0)
                    hw_out = vp.datum_width_mm / 2.0 + (vp.outer_diameter_mm - vp.pitch_diameter_mm) / 2.0 * math.tan(half_ang)
                    hw_root = max(0.5, vp.datum_width_mm / 2.0 - (vp.pitch_diameter_mm - vp.root_diameter_mm) / 2.0 * math.tan(half_ang))
                    y_mid_flank = (vp.outer_diameter_mm + vp.root_diameter_mm) / 4.0
                    g_x_mid = self._m2s(v_sec, g_last, vp.outer_diameter_mm / 2.0, 0)[0] * 1000.0
                    self._add_dim_model(drw, v_sec, (g_last - (hw_out + hw_root) / 2.0, y_mid_flank, 0), (g_last + (hw_out + hw_root) / 2.0, y_mid_flank, 0), (g_x_mid - 10, y_top + 22), suffix=vp.groove_angle_tol, allow_angular=True)
                    if vp.groove_count >= 2:
                        g_prev = g_last - vp.groove_pitch_mm
                        gx_p = self._m2s(v_sec, (g_prev + g_last) / 2.0, vp.outer_diameter_mm / 2.0, 0)[0] * 1000.0
                        self._add_dim_model(drw, v_sec, (g_prev - hw_root, vp.root_diameter_mm / 2.0, 0), (g_last - hw_root, vp.root_diameter_mm / 2.0, 0), (gx_p, y_top + 10), e1_type="VERTEX", e2_type="VERTEX", suffix=vp.groove_pitch_tol)

                if v_end:
                    ec = self._m2s(v_end, 0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    self._add_dim_model(drw, v_end, (0, -vp.bore_diameter_mm / 2.0, 0), None, (ecx - 50, ecy - 50), suffix=vp.bore_tolerance)
                    if vp.keyway_width_mm > 0.1 and vp.keyway_total_height_mm > vp.bore_diameter_mm:
                        kw_top = vp.keyway_total_height_mm - vp.bore_diameter_mm / 2.0
                        kw_mid = (vp.bore_diameter_mm / 2.0 + kw_top) / 2.0
                        self._add_dim_model(drw, v_end, (0, kw_mid, -vp.keyway_width_mm / 2.0), (0, kw_mid, vp.keyway_width_mm / 2.0), (ecx, ecy + 46), suffix=vp.keyway_width_tol)
                        self._add_dim_model(drw, v_end, (0, kw_top, 0), (0, -vp.bore_diameter_mm / 2.0, 0), (ecx + 46, ecy + 2), override_text=f"{vp.keyway_total_height_mm:g} ({vp.keyway_height_tol})")
                    self._add_centermark(drw, v_end, (vp.total_width_mm, 0, vp.outer_diameter_mm / 2.0))

            elif spec.category == "plate_with_holes" and spec.plate:
                bottom_left_occupied = True
                p = spec.plate
                # Auto choose clean scale if recommended doesn't fit nicely
                max_draw_w = sh_w_mm * 0.66
                if p.length_mm * scale_dec > max_draw_w:
                    den = math.ceil(p.length_mm / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.44) / 1000.0, (sh_h_mm * 0.76) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.87) / 1000.0, (sh_h_mm * 0.76) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.37) / 1000.0, (sh_h_mm * 0.42) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.25, scale_dec * 0.75)
                    self._set_view_display_mode(v_iso, False, 3, False, True, False)

                _ = unwrap(drw.EditRebuild3)

                if v_front:
                    L, W, t = p.length_mm, p.width_mm, p.thickness_mm
                    p_bl = self._m2s(v_front, -L / 2.0, 0, t)
                    p_tr = self._m2s(v_front, L / 2.0, W, t)
                    x0, y0 = p_bl[0] * 1000.0, p_bl[1] * 1000.0
                    x1, y1 = p_tr[0] * 1000.0, p_tr[1] * 1000.0
                    xc, yc = (x0 + x1) / 2.0, (y0 + y1) / 2.0

                    self._add_dim_model(drw, v_front, (-L / 2.0, W / 2.0, t), (L / 2.0, W / 2.0, t), (xc, y0 - 24))
                    # Pick an X clear of any holes near bottom edge so height always measures exact W (not W - hole_y)
                    probe_x = L * 0.13
                    self._add_dim_model(drw, v_front, (probe_x, W, t), (probe_x, 0, t), (x1 + 16, yc))

                    if p.holes:
                        # Group holes by Y row so multi-row plates dimension cleanly without diagonal crossing
                        rows: dict = {}
                        for h in p.holes:
                            hx = (h.x_mm - L / 2.0) if p.origin_mode == "bottom_left" else h.x_mm
                            rows.setdefault(round(h.y_mm, 1), []).append((hx, h.y_mm, h.diameter_mm))

                        all_h_pts = []
                        sorted_ys = sorted(rows.keys())
                        first_row = sorted(rows[sorted_ys[0]], key=lambda item: item[0])
                        h0 = first_row[0]
                        prefix_h = f"{len(p.holes)}×<MOD-DIAM>" if len(p.holes) > 1 else "<MOD-DIAM>"
                        self._add_dim_model(drw, v_front, (h0[0], h0[1] + h0[2] / 2.0, t), None, (x0 + 12, y1 + 15), prefix=prefix_h)

                        # Chain horizontal pitches along the bottom-most row
                        for i in range(len(first_row) - 1):
                            ha, hb = first_row[i], first_row[i + 1]
                            if abs(hb[0] - ha[0]) > 1.0:
                                mid_x = self._m2s(v_front, (ha[0] + hb[0]) / 2.0, ha[1], t)[0] * 1000.0
                                self._add_dim_model(drw, v_front, (ha[0], ha[1] + ha[2] / 2.0, t), (hb[0], hb[1] + hb[2] / 2.0, t), (mid_x, y0 - 12))
                        h_last = first_row[-1]
                        mid_r = self._m2s(v_front, (h_last[0] + L / 2.0) / 2.0, h_last[1], t)[0] * 1000.0
                        self._add_dim_model(drw, v_front, (h_last[0], h_last[1] + h_last[2] / 2.0, t), (L / 2.0, W / 2.0, t), (mid_r, y0 - 12))

                        # Vertical offset from bottom edge for each distinct row (up to 3 rows)
                        for r_idx, yk in enumerate(sorted_ys[:3]):
                            rep = sorted(rows[yk], key=lambda item: item[0])[0]
                            self._add_dim_model(drw, v_front, (rep[0], rep[1] + rep[2] / 2.0, t), (-L / 2.0 + 20, 0, t), (x0 - 14 - r_idx * 10, y0 + 2 + r_idx * 10))

                        for yk in sorted_ys:
                            all_h_pts.extend(rows[yk])
                        for hx, hy, hd in all_h_pts:
                            self._add_centermark(drw, v_front, (hx, hy + hd / 2.0, t))

                if v_right:
                    L, W, t = p.length_mm, p.width_mm, p.thickness_mm
                    p_rl = self._m2s(v_right, L / 2.0, W / 2.0, 0)
                    p_rr = self._m2s(v_right, L / 2.0, W / 2.0, t)
                    ry_bot = self._m2s(v_right, L / 2.0, 0, 0)[1] * 1000.0
                    self._add_dim_model(drw, v_right, (L / 2.0, W / 2.0, 0), (L / 2.0, W / 2.0, t), ((p_rl[0] + p_rr[0]) * 500.0, ry_bot - 14), prefix="t=")

            elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt:
                s = spec.shaft_or_bolt
                L = sum(st.length_mm for st in s.steps) or s.total_length_mm
                max_draw_w = sh_w_mm * 0.62
                if L * scale_dec > max_draw_w:
                    den = math.ceil(L / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.42) / 1000.0, (sh_h_mm * 0.74) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                    if s.end_bolt_holes or s.radial_holes:
                        try:
                            self._set_view_display_mode(v_front, False, 1, False, True, False)
                        except Exception as exc:
                            logger.debug("v_front hidden lines toggle skipped: %s", exc)
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.85) / 1000.0, (sh_h_mm * 0.74) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                iso_x_frac = 0.78 if is_landscape_a4 else 0.23
                iso_y_frac = 0.44 if is_landscape_a4 else 0.42
                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * iso_x_frac) / 1000.0, (sh_h_mm * iso_y_frac) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.55, scale_dec * 0.55)
                    self._set_view_display_mode(v_iso, False, 3, False, True, False)

                try:
                    drw.Extension.SetUserPreferenceToggle(29, 0, True)
                    drw.InsertModelAnnotations3(0, 16, True, True, False, False)
                except Exception:
                    pass

                _ = unwrap(drw.EditRebuild3)

                max_r_mm = max((st.diameter_mm / 2.0 for st in s.steps), default=10.0)
                max_r_s = max_r_mm * scale_dec

                if v_front and s.steps:
                    p_l = self._m2s(v_front, 0, 0, 0)
                    p_r = self._m2s(v_front, L, 0, 0)
                    x0, x1 = p_l[0] * 1000.0, p_r[0] * 1000.0
                    yc = p_l[1] * 1000.0
                    r0 = s.steps[0].diameter_mm / 2.0
                    r_end = s.steps[-1].diameter_mm / 2.0
                    r_bore_sh = max(0.0, s.bore_diameter_mm / 2.0)

                    def _face_probe_y(r_outer: float) -> float:
                        if r_bore_sh > 0.05 and r_outer > r_bore_sh + 0.1:
                            return (r_bore_sh + r_outer) / 2.0
                        return r_outer * 0.35

                    # Non-redundant GB step-length selection: for >=3 steps skip ONLY the widest interior step
                    # so both end steps and all shorter steps are explicitly dimensioned; for 2 steps dim step 0.
                    if len(s.steps) >= 3:
                        skip_len_idx: Optional[int] = max(
                            range(1, len(s.steps) - 1),
                            key=lambda i: s.steps[i].length_mm,
                        )
                    elif len(s.steps) == 2:
                        skip_len_idx = 1
                    else:
                        skip_len_idx = 0

                    # Precompute stagger flags for narrow adjacent steps (< 18mm on sheet)
                    step_stagger: dict[int, bool] = {}
                    prev_dim_idx: Optional[int] = None
                    prev_staggered = False
                    any_staggered = False
                    for idx_st, st in enumerate(s.steps):
                        if idx_st == skip_len_idx:
                            continue
                        narrow_pair = (
                            prev_dim_idx == idx_st - 1
                            and (
                                st.length_mm * scale_dec < 18.0
                                or s.steps[idx_st - 1].length_mm * scale_dec < 18.0
                            )
                        )
                        cur_stagger = (not prev_staggered) if narrow_pair else False
                        step_stagger[idx_st] = cur_stagger
                        if cur_stagger:
                            any_staggered = True
                        prev_dim_idx = idx_st
                        prev_staggered = cur_stagger

                    y_total_len = yc - max_r_s - (30.0 if any_staggered else 24.0)
                    # Total axial length L: chamfer-safe end-face probes first, outer fallback if None
                    if (
                        self._add_dim_model(
                            drw,
                            v_front,
                            (0.0, _face_probe_y(r0), 0),
                            (L, _face_probe_y(r_end), 0),
                            ((x0 + x1) / 2.0, y_total_len),
                            expected_mm=L,
                        )
                        is None
                    ):
                        self._add_dim_model(
                            drw,
                            v_front,
                            (-0.4, 0.0, 0),
                            (L + 0.4, 0.0, 0),
                            ((x0 + x1) / 2.0, y_total_len),
                            expected_mm=L,
                        )

                    # Multi-step axial lengths & step diameters
                    cx_step = 0.0
                    for idx_st, st in enumerate(s.steps):
                        x_next = cx_step + st.length_mm
                        r_st = st.diameter_mm / 2.0
                        r_prev = s.steps[idx_st - 1].diameter_mm / 2.0 if idx_st > 0 else 0.0
                        r_next = s.steps[idx_st + 1].diameter_mm / 2.0 if idx_st < len(s.steps) - 1 else 0.0

                        lc = max(0.0, min(st.left_chamfer_mm, r_st - 0.1, st.length_mm / 3.0))
                        rc = max(0.0, min(st.right_chamfer_mm, r_st - 0.1, st.length_mm / 3.0))
                        x_mid = cx_step + lc + (st.length_mm - lc - rc) / 2.0
                        mid_s = self._m2s(v_front, x_mid, 0, 0)[0] * 1000.0
                        len_mid_s = self._m2s(v_front, (cx_step + x_next) / 2.0, 0, 0)[0] * 1000.0

                        if idx_st != skip_len_idx:
                            y_step_len = yc - max_r_s - (20.0 if step_stagger.get(idx_st) else 12.0)
                            y_st_face = _face_probe_y(r_st)
                            p_left = (0.0 if idx_st == 0 else cx_step, y_st_face, 0)
                            p_right = (L if idx_st == len(s.steps) - 1 else x_next, y_st_face, 0)
                            p_left_fb = (-0.4, 0.0, 0) if idx_st == 0 else (cx_step, (r_st + r_prev) / 2.0, 0)
                            p_right_fb = (
                                (L + 0.4, 0.0, 0)
                                if idx_st == len(s.steps) - 1
                                else (x_next, (r_st + r_next) / 2.0, 0)
                            )
                            if (
                                self._add_dim_model(
                                    drw,
                                    v_front,
                                    p_left,
                                    p_right,
                                    (len_mid_s, y_step_len),
                                    expected_mm=st.length_mm,
                                )
                                is None
                            ):
                                self._add_dim_model(
                                    drw,
                                    v_front,
                                    p_left_fb,
                                    p_right_fb,
                                    (len_mid_s, y_step_len),
                                    expected_mm=st.length_mm,
                                )

                        # Place ALL step diameters strictly OUTSIDE the shaft envelope
                        if idx_st == 0 and len(s.steps) > 1:
                            txt_pos = (x0 - 20.0, yc)
                        elif idx_st == len(s.steps) - 1:
                            txt_pos = (x1 + 20.0, yc)
                        else:
                            txt_pos = (mid_s, yc + max_r_s + 12.0 + (idx_st % 2) * 9.0)

                        # Exposed shoulder fallback coordinates if silhouette probe returns None
                        if r_st > r_prev + 0.05:
                            px_d = cx_step + (lc if lc > 0.01 else 0.0)
                            py_d = (r_st + r_prev) / 2.0
                        elif r_st > r_next + 0.05:
                            px_d = x_next - (rc if rc > 0.01 else 0.0)
                            py_d = (r_st + r_next) / 2.0
                        else:
                            px_d = x_next - (rc if rc > 0.01 else 0.0)
                            py_d = r_st * 0.5

                        # Probe the two horizontal cylinder silhouette edges FIRST with expected_mm=st.diameter_mm
                        if st.is_threaded:
                            t_txt = st.thread_spec or f"M{st.diameter_mm:g}"
                            dd_st = self._add_dim_model(
                                drw,
                                v_front,
                                (x_mid, r_st, 0),
                                (x_mid, -r_st, 0),
                                txt_pos,
                                override_text=t_txt,
                                expected_mm=st.diameter_mm,
                            )
                            if dd_st is None:
                                self._add_dim_model(
                                    drw,
                                    v_front,
                                    (px_d, py_d, 0),
                                    None,
                                    txt_pos,
                                    override_text=t_txt,
                                    expected_mm=st.diameter_mm,
                                )
                        else:
                            dd_st = self._add_dim_model(
                                drw,
                                v_front,
                                (x_mid, r_st, 0),
                                (x_mid, -r_st, 0),
                                txt_pos,
                                prefix="<MOD-DIAM>",
                                suffix=st.tolerance or "",
                                expected_mm=st.diameter_mm,
                            )
                            if dd_st is None:
                                self._add_dim_model(
                                    drw,
                                    v_front,
                                    (px_d, py_d, 0),
                                    None,
                                    txt_pos,
                                    prefix="<MOD-DIAM>",
                                    suffix=st.tolerance or "",
                                    expected_mm=st.diameter_mm,
                                )
                        cx_step = x_next

                    # Crisp callout notes for wrench flats & radial holes clear of shaft body and dims
                    front_feat_notes: List[str] = []
                    for wf in s.wrench_flats:
                        if wf.across_flats_mm > 0.0:
                            front_feat_notes.append(f"双扁方对边 {wf.across_flats_mm:g}")
                    for rh in s.radial_holes:
                        if rh.diameter_mm > 0.0:
                            if rh.through_all or not rh.depth_mm:
                                front_feat_notes.append(f"径向孔 Φ{rh.diameter_mm:g} 贯穿")
                            else:
                                front_feat_notes.append(f"径向孔 Φ{rh.diameter_mm:g} 深{rh.depth_mm:g}")
                    if front_feat_notes:
                        feat_y = (
                            yc + max_r_s + 26.0
                            if (yc + max_r_s + 26.0) <= (sh_h_mm - 18.0)
                            else max(y_total_len - 10.0, 20.0)
                        )
                        self._add_note(drw, "\n".join(front_feat_notes), max(x0, 26.0), feat_y, font_mm=3.0)

                    # Draw full-span horizontal centerline AFTER dimensioning so it never intercepts edge picks
                    drw.ActivateView(v_front.Name)
                    vp = unwrap(v_front.Position)
                    drw.SketchManager.CreateCenterLine(p_l[0] - vp[0] - 0.006, 0.0, 0.0, p_r[0] - vp[0] + 0.006, 0.0, 0.0)

                if v_right and s.steps:
                    self._add_centermark(drw, v_right, (L, 0, s.steps[-1].diameter_mm / 2.0))
                    if s.end_bolt_holes:
                        ec = self._m2s(v_right, L, 0, 0)
                        ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                        eh_lines: List[str] = []
                        for eh in s.end_bolt_holes:
                            if eh.count < 1 or eh.diameter_mm <= 0.0 or eh.depth_mm <= 0.0:
                                continue
                            end_cn = "右端" if eh.end == "right" else "左端"
                            hole_lbl = (
                                sanitize_sw_note_text(eh.thread_spec.strip())
                                if (eh.thread_spec and eh.thread_spec.strip())
                                else f"Φ{eh.diameter_mm:g}"
                            )
                            pcd_part = f" (PCD Φ{eh.pcd_mm:g})" if eh.pcd_mm > 0.1 else ""
                            eh_lines.append(f"{end_cn}: {eh.count}×{hole_lbl} 深{eh.depth_mm:g}{pcd_part}")
                        if eh_lines:
                            note_x = min(ecx - max_r_s - 6.0, sh_w_mm - 62.0)
                            self._add_note(
                                drw,
                                "\n".join(eh_lines),
                                max(note_x, 26.0),
                                ecy - max_r_s - 12.0,
                                font_mm=3.0,
                            )

            elif spec.category == "bushing_or_flange" and spec.bushing_or_flange:
                bf = spec.bushing_or_flange
                max_dim = max(bf.outer_diameter_mm, bf.hub_diameter_mm, bf.total_length_mm)
                if max_dim * scale_dec > sh_h_mm * 0.56:
                    den = math.ceil(max_dim / (sh_h_mm * 0.52))
                    num, scale_dec = 1.0, 1.0 / den

                v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.62) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_end:
                    v_end.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_sec = None
                if v_end:
                    drw.ActivateView(v_end.Name)
                    rad_m = (bf.outer_diameter_mm / 2.0 + 8.0) / 1000.0
                    drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                    v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.28) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0, "A", 0, None, 0.0)
                    if v_sec:
                        v_sec.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.86) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.55, scale_dec * 0.55)
                    self._set_view_display_mode(v_iso, False, 3, False, True, False)
                _ = unwrap(drw.EditRebuild3)

                L = bf.total_length_mm
                r_out = bf.outer_diameter_mm / 2.0
                r_bore = max(0.0, bf.bore_diameter_mm / 2.0)
                has_hub = (
                    bf.hub_diameter_mm > 0.1
                    and 0.0 < bf.hub_length_mm < L
                    and abs(bf.hub_diameter_mm - bf.outer_diameter_mm) > 0.1
                )
                r_right = (bf.hub_diameter_mm / 2.0) if has_hub else r_out
                od_dim = None
                bore_dim = None
                hub_dim = None

                if v_sec:
                    p0 = self._m2s(v_sec, 0, r_out, 0)
                    p1 = self._m2s(v_sec, L, r_out, 0)
                    x_min, x_max = min(p0[0], p1[0]) * 1000.0, max(p0[0], p1[0]) * 1000.0
                    xc = (x_min + x_max) / 2.0
                    yc = self._m2s(v_sec, L / 2.0, 0, 0)[1] * 1000.0
                    r_s = max(r_out, r_right) * scale_dec
                    y_probe_l = (r_bore + r_out) / 2.0
                    y_probe_r = (r_bore + r_right) / 2.0
                    # Bore centerline
                    if bf.bore_diameter_mm > 0.1:
                        drw.ActivateView(v_sec.Name)
                        sc1 = self._m2s(v_sec, L / 2.0, r_bore, 0)
                        sc2 = self._m2s(v_sec, L / 2.0, -r_bore, 0)
                        drw.ClearSelection2(True)
                        drw.Extension.SelectByID2("", "EDGE", sc1[0], sc1[1], 0.0, False, 0, self._empty, 0)
                        drw.Extension.SelectByID2("", "EDGE", sc2[0], sc2[1], 0.0, True, 0, self._empty, 0)
                        try:
                            drw.InsertCenterLine2()
                        except Exception:
                            pass
                    # Total length with chamfer-safe flat-face probes + bottom & outer fallbacks
                    len_probes = [
                        ((0.0, y_probe_l, 0.0), (L, y_probe_r, 0.0)),
                        ((0.0, -y_probe_l, 0.0), (L, -y_probe_r, 0.0)),
                        ((-0.2, y_probe_l, 0.0), (L + 0.2, y_probe_r, 0.0)),
                    ]
                    if bf.bore_diameter_mm <= 0.1:
                        len_probes.append(((-0.2, 0.0, 0.0), (L + 0.2, 0.0, 0.0)))
                    for lp1, lp2 in len_probes:
                        if self._add_dim_model(drw, v_sec, lp1, lp2, (xc, yc - r_s - 20.0), expected_mm=L) is not None:
                            break
                    if has_hub:
                        flange_l = L - bf.hub_length_mm
                        xf_mid = self._m2s(v_sec, flange_l / 2.0, 0, 0)[0] * 1000.0
                        y_step_mid = (r_right + r_out) / 2.0
                        if (
                            self._add_dim_model(
                                drw, v_sec, (0.0, y_probe_l, 0.0), (flange_l, y_step_mid, 0.0), (xf_mid, yc - r_s - 10.0), expected_mm=flange_l
                            )
                            is None
                        ):
                            self._add_dim_model(
                                drw, v_sec, (0.0, -y_probe_l, 0.0), (flange_l, -y_step_mid, 0.0), (xf_mid, yc - r_s - 10.0), expected_mm=flange_l
                            )
                        # Hub OD
                        hub_dim = self._add_dim_model(
                            drw,
                            v_sec,
                            (flange_l + bf.hub_length_mm / 2.0, r_right, 0.0),
                            (flange_l + bf.hub_length_mm / 2.0, -r_right, 0.0),
                            (x_max + 14.0, yc),
                            prefix="<MOD-DIAM>",
                            expected_mm=bf.hub_diameter_mm,
                        )
                    # Outer flange OD
                    x_od_probe = (L - bf.hub_length_mm) / 2.0 if has_hub else L / 2.0
                    od_dim = self._add_dim_model(
                        drw,
                        v_sec,
                        (x_od_probe, r_out, 0.0),
                        (x_od_probe, -r_out, 0.0),
                        (x_max + (26.0 if has_hub else 18.0), yc),
                        prefix="<MOD-DIAM>",
                        expected_mm=bf.outer_diameter_mm,
                    )
                    if bf.bore_diameter_mm > 0.1:
                        bore_dim = self._add_dim_model(
                            drw,
                            v_sec,
                            (L / 2.0, r_bore, 0.0),
                            (L / 2.0, -r_bore, 0.0),
                            (x_min - 18.0, yc),
                            prefix="<MOD-DIAM>",
                            expected_mm=bf.bore_diameter_mm,
                        )
                if v_end:
                    ec = self._m2s(v_end, 0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    r_end_s = max(r_out, r_right) * scale_dec
                    self._add_centermark(drw, v_end, (0, 0, r_out))

                    # Automatic fallback on v_end for any diameter that failed on v_sec
                    if od_dim is None:
                        od_txt = (ecx - r_end_s - 14.0, ecy + r_end_s + 8.0)
                        for p_od in ((0.0, r_out, 0.0), (0.0, 0.0, r_out)):
                            if self._add_dim_model(drw, v_end, p_od, None, od_txt, prefix="<MOD-DIAM>", expected_mm=bf.outer_diameter_mm) is not None:
                                break
                    if bf.bore_diameter_mm > 0.1 and bore_dim is None:
                        bore_txt = (ecx - r_end_s - 14.0, ecy - r_end_s - 8.0)
                        for p_br in ((0.0, r_bore, 0.0), (0.0, 0.0, r_bore)):
                            if self._add_dim_model(drw, v_end, p_br, None, bore_txt, prefix="<MOD-DIAM>", expected_mm=bf.bore_diameter_mm) is not None:
                                break
                    if has_hub and hub_dim is None:
                        hub_txt = (ecx + r_end_s + 16.0, ecy - 6.0)
                        for p_hb in ((L, r_right, 0.0), (L, 0.0, r_right)):
                            if self._add_dim_model(drw, v_end, p_hb, None, hub_txt, prefix="<MOD-DIAM>", expected_mm=bf.hub_diameter_mm) is not None:
                                break

                    if bf.bolt_hole_count > 0 and bf.bolt_circle_diameter_mm > 0 and bf.bolt_hole_diameter_mm > 0:
                        pcd_r = bf.bolt_circle_diameter_mm / 2.0
                        hr = bf.bolt_hole_diameter_mm / 2.0
                        try:
                            drw.ActivateView(v_end.Name)
                            seg = drw.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, pcd_r / 1000.0)
                            if seg:
                                seg.ConstructionGeometry = True
                        except Exception as exc:
                            logger.debug("Bolt circle construction geometry skipped: %s", exc)
                        bh_txt = (ecx + r_end_s + 14.0, ecy + r_end_s + 10.0)
                        for p_bh in (
                            (0.0, pcd_r + hr, 0.0),
                            (0.0, 0.0, pcd_r + hr),
                            (0.0, 0.0, -(pcd_r + hr)),
                        ):
                            if (
                                self._add_dim_model(
                                    drw,
                                    v_end,
                                    p_bh,
                                    None,
                                    bh_txt,
                                    prefix=f"{bf.bolt_hole_count}×<MOD-DIAM>",
                                    expected_mm=bf.bolt_hole_diameter_mm,
                                )
                                is not None
                            ):
                                break
                        self._add_note(
                            drw,
                            f"PCD Φ{bf.bolt_circle_diameter_mm:g}",
                            ecx + max(16.0, r_end_s * 0.45),
                            ecy - r_end_s - 12.0,
                            font_mm=3.2,
                        )

            elif spec.category == "profile_tube" and spec.profile_tube:
                pt = spec.profile_tube
                max_draw_w = sh_w_mm * 0.58
                if pt.length_mm * scale_dec > max_draw_w:
                    den = math.ceil(pt.length_mm / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.38) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.80) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                iso_x_frac = 0.78 if is_landscape_a4 else 0.28
                iso_y_frac = 0.44 if is_landscape_a4 else 0.38
                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * iso_x_frac) / 1000.0, (sh_h_mm * iso_y_frac) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.35, scale_dec * 0.75)
                    self._set_view_display_mode(v_iso, False, 3, False, True, False)
                _ = unwrap(drw.EditRebuild3)

                if v_front:
                    L, H, W = pt.length_mm, pt.height_mm, pt.width_mm
                    pl = self._m2s(v_front, -L / 2.0, -H / 2.0, W / 2.0)
                    pr = self._m2s(v_front, L / 2.0, H / 2.0, W / 2.0)
                    xc = (pl[0] + pr[0]) * 500.0
                    y0 = min(pl[1], pr[1]) * 1000.0
                    self._add_dim_model(drw, v_front, (-L / 2.0, 0, W / 2.0), (L / 2.0, 0, W / 2.0), (xc, y0 - 16))
                if v_right:
                    L, H, W, t_wall = pt.length_mm, pt.height_mm, pt.width_mm, pt.wall_thickness_mm
                    ec = self._m2s(v_right, L / 2.0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    if pt.profile_type == "round_pipe":
                        self._add_dim_model(drw, v_right, (L / 2.0, 0, W / 2.0), None, (ecx + 22, ecy + 22), prefix="<MOD-DIAM>")
                    else:
                        # Probe slightly outside the outer walls so SelectByID2 strictly snaps to outer walls (never inner hollow walls!)
                        pad = max(0.8, min(t_wall * 0.25, 1.5))
                        self._add_dim_model(drw, v_right, (L / 2.0, 0, -(W / 2.0 + pad)), (L / 2.0, 0, W / 2.0 + pad), (ecx, ecy - H * scale_dec / 2.0 - 14))
                        self._add_dim_model(drw, v_right, (L / 2.0, H / 2.0 + pad, 0), (L / 2.0, -(H / 2.0 + pad), 0), (ecx + W * scale_dec / 2.0 + 16, ecy))

            else:
                # Smart auto-scaled views for custom_script parts using actual 3D bounding box & feature type!
                bbox = view_names.get("_bbox_mm")
                bbox_raw = view_names.get("_bbox_raw_mm")
                is_revolved = bool(view_names.get("_has_revolve")) and bbox and abs(bbox[1] - bbox[2]) < max(bbox[1], bbox[2], 1.0) * 0.15

                if is_revolved and bbox:
                    dx, dy, dz = bbox
                    max_d = max(dy, dz)
                    if dx <= max_d * 1.25:
                        # Disc / bushing / roller-shaped revolved part: Full Section View A-A + End View + Iso
                        need_den = max(max_d / (sh_h_mm * 0.44), (dx + max_d) / (sh_w_mm * 0.62), 1.0)
                        if need_den > 1.0:
                            for std_den in (1.5, 2, 2.5, 4, 5, 10, 20):
                                if std_den >= need_den:
                                    num, den = 1.0, float(std_den)
                                    scale_dec = num / den
                                    break

                        v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.60) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0)
                        sheet.SetScale(num, den, False, False)
                        if v_end:
                            v_end.UseSheetScale = 1
                        _ = unwrap(drw.EditRebuild3)

                        v_sec = None
                        if v_end:
                            drw.ActivateView(v_end.Name)
                            rad_m = (max_d / 2.0 + 8.0) / 1000.0
                            drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                            v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.27) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0, "A", 0, None, 0.0)
                            if v_sec:
                                v_sec.UseSheetScale = 1

                        v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.85) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                        if v_iso:
                            v_iso.ScaleDecimal = min(0.65, scale_dec * 0.65)
                            self._set_view_display_mode(v_iso, False, 3, False, True, False)
                        _ = unwrap(drw.EditRebuild3)

                        disc_od_dim = None
                        if v_sec and bbox_raw:
                            xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                            x_mid_b = (xmin_b + xmax_b) / 2.0
                            p_l = self._m2s(v_sec, xmin_b, 0, 0)
                            p_r = self._m2s(v_sec, xmax_b, 0, 0)
                            sx_min, sx_max = min(p_l[0], p_r[0]) * 1000.0, max(p_l[0], p_r[0]) * 1000.0
                            sxc = (sx_min + sx_max) / 2.0
                            syc = p_l[1] * 1000.0
                            r_s = (max_d / 2.0) * scale_dec
                            # Overall axial width on section view: centerline end faces first, outer fallback
                            if (
                                self._add_dim_model(
                                    drw, v_sec, (xmin_b, 0, 0), (xmax_b, 0, 0), (sxc, syc - r_s - 16), expected_mm=dx
                                )
                                is None
                            ):
                                self._add_dim_model(
                                    drw, v_sec, (xmin_b - 0.5, 0, 0), (xmax_b + 0.5, 0, 0), (sxc, syc - r_s - 16), expected_mm=dx
                                )
                            disc_od_dim = self._add_dim_model(
                                drw,
                                v_sec,
                                (x_mid_b, ymax_b, 0),
                                (x_mid_b, ymin_b, 0),
                                (sx_max + 16, syc),
                                prefix="<MOD-DIAM>",
                                expected_mm=max_d,
                            )
                            # Keep A-A label cleanly below top-left border box
                            try:
                                for n in unwrap(v_sec.GetNotes) or []:
                                    if "A" in str(unwrap(n.GetText)):
                                        unwrap(n.GetAnnotation).SetPosition2(sxc / 1000.0, min((syc + r_s + 14), sh_h_mm - 26.0) / 1000.0, 0.0)
                            except Exception:
                                pass
                        if v_end and bbox_raw:
                            xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                            x_mid_b = (xmin_b + xmax_b) / 2.0
                            ec = self._m2s(v_end, x_mid_b, 0, 0)
                            ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                            r_s = (max_d / 2.0) * scale_dec
                            if disc_od_dim is None:
                                for p_od in ((x_mid_b, 0, zmax_b), (x_mid_b, ymax_b, 0)):
                                    if (
                                        self._add_dim_model(
                                            drw,
                                            v_end,
                                            p_od,
                                            None,
                                            (ecx - r_s - 8, ecy + r_s + 8),
                                            prefix="<MOD-DIAM>",
                                            expected_mm=max_d,
                                        )
                                        is not None
                                    ):
                                        break
                            self._add_centermark(drw, v_end, (x_mid_b, 0, zmax_b))
                    else:
                        # Shaft-like revolved part (dx > max_d * 1.25): Front View + Right End View + Iso (no longitudinal section!)
                        need_den = max(dx / (sh_w_mm * 0.58), max_d / (sh_h_mm * 0.42), 1.0)
                        if need_den > 1.0:
                            for std_den in (1.5, 2, 2.5, 4, 5, 10, 20):
                                if std_den >= need_den:
                                    num, den = 1.0, float(std_den)
                                    scale_dec = num / den
                                    break

                        v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.40) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                        sheet.SetScale(num, den, False, False)
                        if v_front:
                            v_front.UseSheetScale = 1
                        _ = unwrap(drw.EditRebuild3)

                        v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.84) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0, False)
                        if v_right:
                            v_right.UseSheetScale = 1

                        iso_x_frac = 0.78 if is_landscape_a4 else 0.24
                        iso_y_frac = 0.44 if is_landscape_a4 else 0.40
                        v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * iso_x_frac) / 1000.0, (sh_h_mm * iso_y_frac) / 1000.0, 0.0)
                        if v_iso:
                            v_iso.ScaleDecimal = min(0.55, scale_dec * 0.55)
                            self._set_view_display_mode(v_iso, False, 3, False, True, False)
                        _ = unwrap(drw.EditRebuild3)

                        shaft_od_dim = None
                        if v_front and bbox_raw:
                            xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                            x_mid_b = (xmin_b + xmax_b) / 2.0
                            p_l = self._m2s(v_front, xmin_b, 0, 0)
                            p_r = self._m2s(v_front, xmax_b, 0, 0)
                            fxc = (p_l[0] + p_r[0]) * 500.0
                            fyc = p_l[1] * 1000.0
                            r_s = (max_d / 2.0) * scale_dec
                            if (
                                self._add_dim_model(
                                    drw, v_front, (xmin_b, 0, 0), (xmax_b, 0, 0), (fxc, fyc - r_s - 18.0), expected_mm=dx
                                )
                                is None
                            ):
                                self._add_dim_model(
                                    drw, v_front, (xmin_b - 0.5, 0, 0), (xmax_b + 0.5, 0, 0), (fxc, fyc - r_s - 18.0), expected_mm=dx
                                )
                            shaft_od_dim = self._add_dim_model(
                                drw,
                                v_front,
                                (x_mid_b, ymax_b, 0),
                                (x_mid_b, ymin_b, 0),
                                (fxc, fyc + r_s + 14.0),
                                prefix="<MOD-DIAM>",
                                expected_mm=max_d,
                            )
                        if v_right and bbox_raw:
                            xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                            x_mid_b = (xmin_b + xmax_b) / 2.0
                            ec = self._m2s(v_right, x_mid_b, 0, 0)
                            ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                            r_s = (max_d / 2.0) * scale_dec
                            if shaft_od_dim is None:
                                for p_od in ((x_mid_b, 0, zmax_b), (x_mid_b, ymax_b, 0)):
                                    if (
                                        self._add_dim_model(
                                            drw,
                                            v_right,
                                            p_od,
                                            None,
                                            (ecx + r_s + 8, ecy + r_s + 8),
                                            prefix="<MOD-DIAM>",
                                            expected_mm=max_d,
                                        )
                                        is not None
                                    ):
                                        break
                            self._add_centermark(drw, v_right, (x_mid_b, 0, zmax_b))
                else:
                    bottom_left_occupied = True
                    if bbox:
                        dx, dy, dz = bbox
                        max_w_span = max(dx, dz, 10.0)
                        max_h_span = max(dy, dz, 10.0)
                        need_den = max(max_w_span / (sh_w_mm * 0.34), max_h_span / (sh_h_mm * 0.38), 1.0)
                        if need_den > 1.0:
                            for std_den in (1.5, 2, 2.5, 4, 5, 10, 20):
                                if std_den >= need_den:
                                    num, den = 1.0, float(std_den)
                                    scale_dec = num / den
                                    break

                    front_x_frac, front_y_frac = (0.26, 0.75) if is_landscape_a4 else (0.28, 0.68)
                    right_x_frac, right_y_frac = (0.60, 0.75) if is_landscape_a4 else (0.60, 0.68)
                    top_x_frac, top_y_frac = (0.26, 0.44) if is_landscape_a4 else (0.28, 0.35)
                    iso_x_frac, iso_y_frac = (0.84, 0.75) if is_landscape_a4 else (0.84, 0.72)

                    want_side = True if view_plan is None else bool(view_plan.need_side_view)
                    brep_axes = view_names.get("_brep_circle_axes")
                    if view_plan is None:
                        if isinstance(brep_axes, dict):
                            want_top = bool(brep_axes.get("has_top_axis_circles", False))
                            want_sec = bool(brep_axes.get("has_multi_depth_z_bores", False))
                        else:
                            want_top = True
                            want_sec = False
                    else:
                        want_top = bool(view_plan.need_top_view)
                        want_sec = bool(view_plan.need_section_aa)

                    front_key = str(view_names.get("_preferred_front_key") or "front")
                    front_model_view = view_names.get(front_key) or view_names["front"]
                    v_front = drw.CreateDrawViewFromModelView3(part_path, front_model_view, (sh_w_mm * front_x_frac) / 1000.0, (sh_h_mm * front_y_frac) / 1000.0, 0.0)
                    sheet.SetScale(num, den, False, False)
                    if v_front:
                        v_front.UseSheetScale = 1
                        tracked_views["front"] = v_front
                    _ = unwrap(drw.EditRebuild3)
                    v_right = None
                    if want_side:
                        v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * right_x_frac) / 1000.0, (sh_h_mm * right_y_frac) / 1000.0, 0.0, False)
                        if v_right:
                            v_right.UseSheetScale = 1
                            tracked_views["right"] = v_right
                            try:
                                self._set_view_display_mode(v_right, False, 1, False, True, False)
                            except Exception as exc:
                                logger.debug("v_right hidden lines toggle skipped: %s", exc)
                    v_top = None
                    if want_top:
                        v_top = drw.CreateUnfoldedViewAt3((sh_w_mm * top_x_frac) / 1000.0, (sh_h_mm * top_y_frac) / 1000.0, 0.0, False)
                        if v_top:
                            v_top.UseSheetScale = 1
                            tracked_views["top"] = v_top
                    v_sec_custom = None
                    sec_axis_used = "vertical"
                    sec_pos_x = sh_w_mm * right_x_frac
                    sec_pos_y = sh_h_mm * (0.40 if is_landscape_a4 else 0.35)
                    if want_sec and v_front:
                        try:
                            drw.ActivateView(v_front.Name)
                            sec_axis_used = (view_plan.section_axis if view_plan else "vertical").lower()
                            sec_off_m = (view_plan.section_offset_mm if view_plan else 0.0) / 1000.0
                            if bbox_raw and len(bbox_raw) >= 6:
                                cx_m = (float(bbox_raw[0]) + float(bbox_raw[3])) / 2000.0
                                cy_m = (float(bbox_raw[1]) + float(bbox_raw[4])) / 2000.0
                            else:
                                cx_m, cy_m = 0.0, 0.0
                            span_m = (max(bbox) / 2.0 + 8.0) / 1000.0 if bbox else 0.04
                            if "horiz" in sec_axis_used:
                                drw.SketchManager.CreateLine(
                                    cx_m - span_m, cy_m + sec_off_m, 0.0,
                                    cx_m + span_m, cy_m + sec_off_m, 0.0,
                                )
                                sec_pos_x = sh_w_mm * front_x_frac
                                sec_pos_y = sh_h_mm * (0.40 if not want_top else 0.22)
                            else:
                                drw.SketchManager.CreateLine(
                                    cx_m + sec_off_m, cy_m - span_m, 0.0,
                                    cx_m + sec_off_m, cy_m + span_m, 0.0,
                                )
                                sec_pos_x = sh_w_mm * right_x_frac
                                if want_side:
                                    sec_pos_y = sh_h_mm * (0.40 if is_landscape_a4 else 0.35)
                                else:
                                    sec_pos_y = sh_h_mm * front_y_frac
                            v_sec_custom = drw.CreateSectionViewAt5(sec_pos_x / 1000.0, sec_pos_y / 1000.0, 0.0, "A", 0, None, 0.0)
                            if v_sec_custom:
                                v_sec_custom.UseSheetScale = 1
                                tracked_views["section_aa"] = v_sec_custom
                                logs.append(f"已按视图规划创建 A-A 剖视图 ({sec_axis_used})")
                        except Exception as exc:
                            logger.debug("Optional custom section A-A skipped: %s", exc)
                            logs.append(f"提示：A-A 剖视图自动创建跳过 ({exc})")
                        # Graceful fallback to hidden-lines-visible Right View if section failed
                        if v_sec_custom is None and v_right is None:
                            try:
                                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * right_x_frac) / 1000.0, (sh_h_mm * right_y_frac) / 1000.0, 0.0, False)
                                if v_right:
                                    v_right.UseSheetScale = 1
                                    tracked_views["right"] = v_right
                                    self._set_view_display_mode(v_right, False, 1, False, True, False)
                                    logs.append("提示：A-A 剖视图未生成，已回退至含隐藏线右视图")
                            except Exception as exc:
                                logger.debug("Fallback hidden-lines right view skipped: %s", exc)
                        elif v_sec_custom is None and v_right is not None:
                            try:
                                self._set_view_display_mode(v_right, False, 1, False, True, False)
                            except Exception as exc:
                                logger.debug("Existing v_right hidden-lines toggle skipped: %s", exc)
                    v_sec = v_sec_custom or v_sec
                    v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * iso_x_frac) / 1000.0, (sh_h_mm * iso_y_frac) / 1000.0, 0.0)
                    if v_iso:
                        v_iso.ScaleDecimal = min(0.55, scale_dec * 0.75)
                        self._set_view_display_mode(v_iso, False, 3, False, True, False)
                        tracked_views["iso"] = v_iso
                    _ = unwrap(drw.EditRebuild3)
                    custom_non_rev_outlines["front"] = self._get_view_outline_mm(v_front)
                    custom_non_rev_outlines["right"] = self._get_view_outline_mm(v_right)
                    custom_non_rev_outlines["top"] = self._get_view_outline_mm(v_top)
                    if v_sec_custom:
                        custom_non_rev_outlines["section_aa"] = self._get_view_outline_mm(v_sec_custom)
                    if bbox:
                        dx_f, dy_f, dz_f = bbox
                        view_fallback_rects["front"] = _fallback_view_rect(sh_w_mm * front_x_frac, sh_h_mm * front_y_frac, dx_f * scale_dec / 2.0, dy_f * scale_dec / 2.0)
                        if v_right:
                            view_fallback_rects["right"] = _fallback_view_rect(sh_w_mm * right_x_frac, sh_h_mm * right_y_frac, dz_f * scale_dec / 2.0, dy_f * scale_dec / 2.0)
                        if v_top:
                            view_fallback_rects["top"] = _fallback_view_rect(sh_w_mm * top_x_frac, sh_h_mm * top_y_frac, dx_f * scale_dec / 2.0, dz_f * scale_dec / 2.0)
                        if v_sec_custom:
                            sec_hw = (dx_f if "horiz" in sec_axis_used else dz_f) * scale_dec / 2.0
                            sec_hh = (dz_f if "horiz" in sec_axis_used else dy_f) * scale_dec / 2.0
                            view_fallback_rects["section_aa"] = _fallback_view_rect(sec_pos_x, sec_pos_y, sec_hw, sec_hh)
                    else:
                        view_fallback_rects["front"] = _fallback_view_rect(sh_w_mm * front_x_frac, sh_h_mm * front_y_frac, 26.0, 22.0)
                        if v_sec_custom:
                            view_fallback_rects["section_aa"] = _fallback_view_rect(sec_pos_x, sec_pos_y, 26.0, 22.0)

                    if bbox_raw and bbox:
                        xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                        dx, dy, dz = bbox
                        x_mid_b = (xmin_b + xmax_b) / 2.0
                        y_mid_b = (ymin_b + ymax_b) / 2.0
                        if v_front:
                            p_bl = self._m2s(v_front, xmin_b, ymin_b, zmax_b)
                            p_tr = self._m2s(v_front, xmax_b, ymax_b, zmax_b)
                            fx0 = min(p_bl[0], p_tr[0]) * 1000.0
                            fx1 = max(p_bl[0], p_tr[0]) * 1000.0
                            fy0 = min(p_bl[1], p_tr[1]) * 1000.0
                            fy1 = max(p_bl[1], p_tr[1]) * 1000.0
                            fxc, fyc = (fx0 + fx1) / 2.0, (fy0 + fy1) / 2.0
                            for y_probe in (y_mid_b, ymin_b + dy * 0.18, ymax_b - dy * 0.18, ymin_b, ymax_b):
                                if (
                                    self._add_dim_model(
                                        drw, v_front, (xmin_b, y_probe, zmax_b), (xmax_b, y_probe, zmax_b), (fxc, fy0 - 14.0), expected_mm=dx
                                    )
                                    is not None
                                ):
                                    break
                            for x_probe in (x_mid_b, xmin_b + dx * 0.18, xmax_b - dx * 0.18, xmin_b, xmax_b):
                                if (
                                    self._add_dim_model(
                                        drw, v_front, (x_probe, ymin_b, zmax_b), (x_probe, ymax_b, zmax_b), (fx1 + 14.0, fyc), expected_mm=dy
                                    )
                                    is not None
                                ):
                                    break
                        if v_right:
                            pr_bl = self._m2s(v_right, xmax_b, ymin_b, zmin_b)
                            pr_tr = self._m2s(v_right, xmax_b, ymax_b, zmax_b)
                            rxc = (pr_bl[0] + pr_tr[0]) * 500.0
                            ry0 = min(pr_bl[1], pr_tr[1]) * 1000.0
                            for y_probe in (y_mid_b, ymin_b + dy * 0.18, ymax_b - dy * 0.18, ymin_b, ymax_b):
                                if (
                                    self._add_dim_model(
                                        drw, v_right, (xmax_b, y_probe, zmin_b), (xmax_b, y_probe, zmax_b), (rxc, ry0 - 14.0), expected_mm=dz
                                    )
                                    is not None
                                ):
                                    break
                        try:
                            drw.InsertModelAnnotations3(0, 16, True, True, False, False)
                        except Exception:
                            pass
                    else:
                        try:
                            drw.InsertModelAnnotations3(0, 32768 + 8 + 16, True, True, False, False)
                        except Exception:
                            pass

            # Technical requirements block & roughness corner note (sanitized & wrapped cleanly)
            safe_roughness = normalize_roughness_to_gb(spec.default_roughness)
            tech_lines, sanitized_user_notes = format_drawing_tech_notes_lines(spec)

            font_mm = 3.5 if use_a3 else 3.1
            line_pitch_mm = font_mm * 1.55

            def _calc_block_h(lines_seq: List[str]) -> float:
                return len(lines_seq) * line_pitch_mm + 4.0

            if use_a3:
                tech_x = 32.0
                max_cols, max_lines = 28, 12
                bottom_floor, y_min_top, y_max_top = 14.0, 56.0, 112.0
                wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=max_cols, max_total_lines=max_lines)
                tech_y = max(y_min_top, min(y_max_top, bottom_floor + _calc_block_h(wrapped_tech_lines)))
            elif is_landscape_a4 and bottom_left_occupied:
                # Dynamic zero-overlap placement using queried v_right & v_top outlines on Landscape A4 (GB title block X=110..292, Y=5..61)
                v_right_out = custom_non_rev_outlines.get("right")
                v_top_out = custom_non_rev_outlines.get("top")
                v_right_ymin_mm = v_right_out[1] if v_right_out is not None else None
                v_top_ymin_mm = v_top_out[1] if v_top_out is not None else None

                wrapped_above = wrap_tech_notes_lines(tech_lines, max_cjk_cols=26, max_total_lines=10)
                block_h_above = _calc_block_h(wrapped_above)

                if v_right_ymin_mm is None and v_top_ymin_mm is None:
                    tech_x = 126.0
                    wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=26, max_total_lines=7)
                    tech_y = max(80.0, min(104.0, 66.0 + _calc_block_h(wrapped_tech_lines)))
                else:
                    above_top_limit = min(v_right_ymin_mm - 16.0, 108.0) if v_right_ymin_mm is not None else 104.0
                    above_tb_avail = above_top_limit - 66.0
                    y_top_avail = min(v_top_ymin_mm - 10.0, 68.0) if v_top_ymin_mm is not None else 68.0
                    bot_left_avail = y_top_avail - 12.0

                    if v_right_ymin_mm is not None and above_top_limit >= 66.0 + block_h_above:
                        tech_x = 126.0
                        wrapped_tech_lines = wrapped_above
                        tech_y = above_top_limit
                    else:
                        wrapped_bl = wrap_tech_notes_lines(tech_lines, max_cjk_cols=22, max_total_lines=10)
                        block_h_bl = _calc_block_h(wrapped_bl)
                        if bot_left_avail >= block_h_bl:
                            tech_x = 30.0
                            wrapped_tech_lines = wrapped_bl
                            tech_y = min(y_top_avail, 12.0 + block_h_bl)
                        elif above_tb_avail >= bot_left_avail:
                            tech_x = 126.0
                            fit_lines = max(1, min(10, int(max(0.0, above_tb_avail - 4.0) // line_pitch_mm)))
                            wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=26, max_total_lines=fit_lines)
                            actual_h = _calc_block_h(wrapped_tech_lines)
                            tech_y = above_top_limit if above_top_limit >= 66.0 + actual_h else 66.0 + actual_h
                        else:
                            tech_x = 30.0
                            fit_lines = max(1, min(10, int(max(0.0, bot_left_avail - 4.0) // line_pitch_mm)))
                            wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=22, max_total_lines=fit_lines)
                            actual_h = _calc_block_h(wrapped_tech_lines)
                            tech_y = min(y_top_avail, 12.0 + actual_h) if y_top_avail >= 12.0 + actual_h else 12.0 + actual_h
            elif is_landscape_a4:
                # Landscape A4 (e.g. 297x210): bottom-left whitespace clear of GB title block (x >= sh_w - 185) and v_iso
                tech_x = 30.0
                max_cols, max_lines = 24, 12
                bottom_floor, y_min_top, y_max_top = 14.0, 52.0, 96.0
                wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=max_cols, max_total_lines=max_lines)
                tech_y = max(y_min_top, min(y_max_top, bottom_floor + _calc_block_h(wrapped_tech_lines)))
            else:
                # Portrait A4 (e.g. 210x297): GB title block spans full bottom (y = 5..61)
                tech_x = 30.0
                max_cols, max_lines = 26, 10
                bottom_floor, y_min_top, y_max_top = 66.0, 82.0, 138.0
                wrapped_tech_lines = wrap_tech_notes_lines(tech_lines, max_cjk_cols=max_cols, max_total_lines=max_lines)
                tech_y = max(y_min_top, min(y_max_top, bottom_floor + _calc_block_h(wrapped_tech_lines)))

            self._add_note(drw, "\n".join(wrapped_tech_lines), tech_x, tech_y, font_mm=font_mm)
            has_chamfer_or_deburr = any(_CHAMFER_OR_DEBURR_RE.search(n) for n in sanitized_user_notes)
            corner_note = f"其余 {safe_roughness}" if has_chamfer_or_deburr else f"其余 {safe_roughness}\n锐边倒钝"
            self._add_note(drw, corner_note, sh_w_mm - 56.0, sh_h_mm - 14.0, font_mm=3.5)

            # Complete-annotation pass via _DimensionSlotAllocator (zero omission, non-overlapping)
            bbox_tuple_raw = view_names.get("_bbox_mm")
            bbox_tuple: Tuple[float, float, float] = (
                (float(bbox_tuple_raw[0]), float(bbox_tuple_raw[1]), float(bbox_tuple_raw[2]))
                if isinstance(bbox_tuple_raw, (tuple, list)) and len(bbox_tuple_raw) >= 3
                else (0.0, 0.0, 0.0)
            )
            ann_items: List[DrawingDimensionItem] = list(getattr(spec, "drawing_annotations", None) or [])
            if not ann_items:
                ann_items = _extract_fallback_drawing_annotations(spec, bbox_tuple)

            reserved: List[Tuple[float, float, float, float]] = []
            # GB title block
            if is_landscape_a4 or use_a3:
                reserved.append((max(25.0, sh_w_mm - 185.0), 5.0, sh_w_mm - 5.0, 61.0))
            else:
                reserved.append((25.0, 5.0, sh_w_mm - 5.0, 61.0))
            # Corner roughness note
            reserved.append((sh_w_mm - 60.0, sh_h_mm - 26.0, sh_w_mm - 5.0, sh_h_mm - 5.0))
            # Tech notes block
            tech_w_est, tech_h_est = _DimensionSlotAllocator.estimate_box("\n".join(wrapped_tech_lines), font_mm=font_mm)
            reserved.append((tech_x - 2.0, tech_y - tech_h_est - 2.0, tech_x + tech_w_est + 2.0, tech_y + 2.0))

            for vk, vobj in (
                ("front", v_front),
                ("right", v_right),
                ("top", v_top),
                ("end", v_end),
                ("section_aa", v_sec),
                ("iso", v_iso),
            ):
                if vobj is not None and vk not in tracked_views:
                    tracked_views[vk] = vobj
            resolved_view_rects: Dict[str, Tuple[float, float, float, float]] = {}
            for vk, vobj in tracked_views.items():
                rect = self._get_view_outline_mm(vobj)
                if rect is None:
                    rect = view_fallback_rects.get(vk)
                if rect is not None:
                    resolved_view_rects[vk] = rect
                    reserved.append(rect)
            for vk, vrect in custom_non_rev_outlines.items():
                if vrect is not None and vk not in resolved_view_rects:
                    resolved_view_rects[vk] = vrect
                    reserved.append(vrect)

            reserved.extend(
                _build_assoc_dim_reserved_rects(resolved_view_rects, self._active_assoc_dim_count)
            )

            allocator = _DimensionSlotAllocator(
                sh_w_mm,
                sh_h_mm,
                margin_left_mm=25.0,
                margin_right_mm=10.0,
                margin_top_mm=10.0,
                margin_bottom_mm=10.0,
                reserved_rects=reserved,
            )

            default_anchor_rect = (
                resolved_view_rects.get("front")
                or resolved_view_rects.get("section_aa")
                or resolved_view_rects.get("right")
                or (sh_w_mm * 0.20, sh_h_mm * 0.55, sh_w_mm * 0.52, sh_h_mm * 0.80)
            )
            dimmed_entity_dias: Set[float] = set()
            seen_feature_keys: List[Tuple[Tuple[int, int, int], float]] = []
            if spec.category == "custom_script":
                seen_linear_spans_mm: List[float] = []
                for vk_dim, vobj_dim, pref_side in (
                    ("front", v_front, "top"),
                    ("top", v_top, "bottom"),
                    ("right", v_right, "right"),
                    ("section_aa", v_sec, "right"),
                ):
                    if vobj_dim is None:
                        continue
                    vrect_dim = resolved_view_rects.get(vk_dim, default_anchor_rect)
                    _cnt, dset = self._dimension_visible_view_entities(
                        drw,
                        vobj_dim,
                        vrect_dim,
                        allocator,
                        spec,
                        preferred_side=pref_side,
                        seen_feature_keys=seen_feature_keys,
                    )
                    dimmed_entity_dias.update(dset)
                    self._dimension_visible_view_linear_edges(
                        drw,
                        vobj_dim,
                        vrect_dim,
                        allocator,
                        spec,
                        seen_spans_mm=seen_linear_spans_mm,
                    )

            callout_lines: List[Tuple[str, str, str, Optional[float]]] = []
            for item in ann_items:
                if item.dim_type == "roughness":
                    continue
                if _should_skip_redundant_assoc_callout(item, self._active_assoc_dim_count, bbox_tuple):
                    continue
                lbl = sanitize_sw_note_text((item.label or "").strip())
                if not lbl:
                    continue
                prefix = sanitize_sw_note_text((item.count_prefix or "").strip())
                tol = sanitize_sw_note_text((item.tolerance or "").strip())
                note_part = sanitize_sw_note_text((item.notes or "").strip())
                full_lbl = lbl if (not prefix or lbl.startswith(prefix)) else f"{prefix}{lbl}"
                if tol and tol not in full_lbl:
                    full_lbl = f"{full_lbl} {tol}"
                if note_part and note_part not in full_lbl:
                    full_lbl = f"{full_lbl} ({note_part})"
                raw_val = getattr(item, "value_mm", None)
                val_f = float(raw_val) if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) and math.isfinite(float(raw_val)) else None
                callout_lines.append((item.view or "front", item.dim_type or "linear", full_lbl, val_f))

            ann_font_mm = 2.6 if use_a3 else 2.4
            placed_note_items = 0
            if spec.category == "custom_script" and callout_lines:
                if self._active_assoc_dim_count >= 4:
                    # Suppress scattered bare floating notes when genuine associative dims succeeded
                    remaining_notes: List[str] = []
                    for _vw_key, dt_key, txt, val_f in callout_lines:
                        if val_f is not None and dt_key.lower() in ("diameter", "radius"):
                            chk_d = val_f if dt_key.lower() == "diameter" else (2.0 * val_f)
                            if any(abs(chk_d - dd_val) <= 0.25 for dd_val in dimmed_entity_dias):
                                continue
                        remaining_notes.append(txt)
                    if remaining_notes:
                        block_lines = ["关键加工特征说明："] + [f"- {txt}" for txt in remaining_notes]
                        block_text = "\n".join(
                            wrap_tech_notes_lines(block_lines, max_cjk_cols=26, max_total_lines=16)
                        )
                        bw, bh = allocator.estimate_box(block_text, font_mm=ann_font_mm)
                        ax, ay = allocator.allocate(
                            default_anchor_rect,
                            "right",
                            bw,
                            bh,
                            gap_mm=6.0,
                            lane_step_mm=6.0,
                        )
                        self._add_note(drw, block_text, ax, ay, font_mm=ann_font_mm)
                        placed_note_items = len(remaining_notes)
                else:
                    # Fallback when fewer than 4 real associative dimensions were created
                    indiv_limit = 10
                    preferred_sides = ("top", "right", "bottom", "left")
                    for idx_c, (vw_key, _dt, txt, _vf) in enumerate(callout_lines[:indiv_limit]):
                        v_rect = resolved_view_rects.get(vw_key.lower(), default_anchor_rect)
                        bw, bh = allocator.estimate_box(txt, font_mm=ann_font_mm)
                        ax, ay = allocator.allocate(
                            v_rect,
                            preferred_sides[idx_c % len(preferred_sides)],
                            bw,
                            bh,
                            gap_mm=4.0,
                            lane_step_mm=6.0,
                        )
                        self._add_note(drw, txt, ax, ay, font_mm=ann_font_mm)
                        placed_note_items += 1
                    overflow = callout_lines[indiv_limit:]
                    if overflow:
                        ov_lines = ["补充标注："] + [f"- {txt}" for _, _, txt, _vf in overflow]
                        ov_text = "\n".join(wrap_tech_notes_lines(ov_lines, max_cjk_cols=24, max_total_lines=16))
                        bw, bh = allocator.estimate_box(ov_text, font_mm=ann_font_mm)
                        ax, ay = allocator.allocate(
                            default_anchor_rect,
                            "right",
                            bw,
                            bh,
                            gap_mm=6.0,
                            lane_step_mm=6.0,
                        )
                        self._add_note(drw, ov_text, ax, ay, font_mm=ann_font_mm)
                        placed_note_items += len(overflow)
            elif callout_lines:
                # For parametric views that already have live associative dimensions, place a compact checklist note only when explicit AI annotations were supplied
                if getattr(spec, "drawing_annotations", None):
                    ov_lines = ["标注清单："] + [f"- {txt}" for _, _, txt, _vf in callout_lines]
                    ov_text = "\n".join(wrap_tech_notes_lines(ov_lines, max_cjk_cols=24, max_total_lines=14))
                    bw, bh = allocator.estimate_box(ov_text, font_mm=ann_font_mm)
                    ax, ay = allocator.allocate(
                        default_anchor_rect,
                        "right",
                        bw,
                        bh,
                        gap_mm=6.0,
                        lane_step_mm=6.0,
                    )
                    self._add_note(drw, ov_text, ax, ay, font_mm=ann_font_mm)
                    placed_note_items += len(callout_lines)

            logs.append(
                f"工程图标注统计：目标 {len(ann_items)} 项（关联尺寸 {self._active_assoc_dim_count} 项 + 补充标注 {placed_note_items} 项）"
            )

            _ = unwrap(drw.EditRebuild3)
            drw.ForceRebuild3(False)
            errs_act = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            try:
                self.sw.ActivateDoc3(unwrap(drw.GetTitle), False, 0, errs_act)
            except Exception as exc:
                logger.debug("ActivateDoc3 on drawing skipped: %s", exc)
            if self.cfg.sw_headless_mode:
                try:
                    _ = unwrap(drw.ViewZoomtofit2)
                except Exception as exc:
                    logger.debug("ViewZoomtofit2 on headless drawing skipped: %s", exc)
            else:
                _ = unwrap(drw.ViewZoomtofit2)

            saved_names = []
            if self.cfg.export_slddrw and drw_path:
                self._save_doc_silent(drw, drw_path, logs)
                saved_names.append(Path(drw_path).name)
            if self.cfg.export_pdf and pdf_path:
                self._save_doc_silent(drw, pdf_path, logs)
                saved_names.append(Path(pdf_path).name)
            if self.cfg.export_dwg and dwg_path:
                self._save_doc_silent(drw, dwg_path, logs)
                saved_names.append(Path(dwg_path).name)
            if (
                drw_png_path
                and self.cfg.export_pdf
                and pdf_path
                and os.path.isfile(pdf_path)
                and (not self.cfg.sw_headless_mode or self.cfg.sw_export_previews_in_headless)
                and _render_pdf_preview_png(pdf_path, drw_png_path)
            ):
                actual_drw_png = drw_png_path
            else:
                actual_drw_png = self._export_preview_png(drw, drw_png_path, "工程图", logs)
            if saved_names:
                logs.append(f"已生成国标工程图: {' & '.join(saved_names)}")
            elif actual_drw_png:
                logs.append(f"已生成国标工程图: {Path(actual_drw_png).name}")
            else:
                logs.append("已完成国标工程图构建（未导出预览图）")
            return actual_drw_png
        finally:
            self._safe_close_doc(drw, drw_title)

    # ------------------------------------------------------------------
    # Full Part + Drawing Entry Point
    # ------------------------------------------------------------------
    def build_part_and_drawing(
        self,
        spec: BlueprintSpec,
        custom_script: str = "",
        source_dxf_path: str = "",
        log_cb: Optional[Callable[[str], None]] = None,
        output_subdir: str = "",
        preview_tag: str = "",
        source_path: str = "",
    ) -> BuildOutput:
        if is_non_part_spec(spec):
            raise NonPartDrawingError(format_non_part_skip_reason(spec))
        self.ensure_connected()
        logs: List[str] = []
        self._active_logs = logs
        self._failed_boss_count = 0
        self._failed_cut_count = 0
        self._failed_feature_details = []
        self._in_build = True

        def emit(msg: str):
            logs.append(msg)
            if log_cb:
                log_cb(msg)

        use_sidecar = False
        dn = sanitize_sw_note_text((spec.drawing_number or "").strip()).strip()
        pn = sanitize_sw_note_text((spec.part_name or "").strip()).strip()
        base_name = sanitize_filename("_".join(p for p in (dn, pn) if p) or "Part")
        prev_suffix = f"_{sanitize_filename(preview_tag)[:16]}" if (preview_tag and preview_tag.strip()) else ""

        if (
            getattr(self.cfg, "output_layout_mode", "centralized") == "sidecar"
            and source_path
            and os.path.isfile(source_path)
        ):
            from .sidecar_store import ensure_companion_dirs, resolve_companion_layout

            layout = resolve_companion_layout(source_path)
            sc_ok, sc_err = ensure_companion_dirs(layout)
            if sc_ok:
                out_root = layout.companion_dir
                parts_dir = layout.companion_dir
                drws_dir = layout.companion_dir
                prev_dir = layout.preview_dir
                base_name = layout.sldprt_path.stem
                prev_suffix = ""
                use_sidecar = True
            else:
                emit(f"[警告] 原图目录不可写，无法创建伴生输出文件夹，已回退到集中输出目录: {sc_err}")

        if not use_sidecar:
            out_root = Path(self.cfg.output_dir)
            parts_dir = self.cfg.resolve_parts_dir()
            drws_dir = self.cfg.resolve_drawings_dir()
            subdir_clean = ""
            if output_subdir and output_subdir.strip():
                subdir_clean = sanitize_filename(
                    output_subdir.replace("/", "_").replace("\\", "_")
                ).strip(". ")[:48]
                if subdir_clean and subdir_clean not in (".", ".."):
                    cand_parts = (parts_dir / subdir_clean).resolve()
                    cand_drws = (drws_dir / subdir_clean).resolve()
                    if cand_parts.is_relative_to(parts_dir.resolve()) and cand_drws.is_relative_to(drws_dir.resolve()):
                        parts_dir = parts_dir / subdir_clean
                        drws_dir = drws_dir / subdir_clean
            prev_dir = out_root / "_previews"
            for d in (out_root, parts_dir, drws_dir, prev_dir):
                d.mkdir(parents=True, exist_ok=True)

        need_keep_prt = bool(self.cfg.export_sldprt or self.cfg.export_slddrw)
        need_drw = bool(self.cfg.export_slddrw or self.cfg.export_pdf or self.cfg.export_dwg)
        if not (need_keep_prt or self.cfg.export_step or need_drw):
            raise ValueError("当前设置未勾选任何导出类型（SLDPRT / STEP / SLDDRW / PDF / DWG），请至少勾选一项。")

        actual_part_path = str(parts_dir / f"{base_name}.SLDPRT") if need_keep_prt else str(prev_dir / f"_tmp_{base_name}{prev_suffix}.SLDPRT")
        step_path = str(parts_dir / f"{base_name}.STEP") if self.cfg.export_step else ""
        drw_path = str(drws_dir / f"{base_name}.SLDDRW") if self.cfg.export_slddrw else ""
        pdf_path = str(drws_dir / f"{base_name}.pdf") if self.cfg.export_pdf else ""
        dwg_path = str(drws_dir / f"{base_name}.dwg") if self.cfg.export_dwg else ""
        prev_3d = str(prev_dir / f"{base_name}{prev_suffix}_3d.png")
        prev_3d_back = str(prev_dir / f"{base_name}{prev_suffix}_3d_back.png")
        actual_prev_3d_back = ""
        prev_drw = str(prev_dir / f"{base_name}{prev_suffix}_drw.png") if need_drw else ""

        try:
            part_tpl = self._resolve_template(self.cfg.part_template, "part", logs=logs)
            with self._headless_build_guard(logs):
                doc = self.sw.NewDocument(part_tpl, 0, 0, 0)
                assert doc is not None, f"无法使用零件模板创建文档: {part_tpl}"
                doc_title = self._safe_get_doc_title(doc)

                try:
                    emit(f"正在构建 3D 模型: {base_name} (模板={spec.category})")
                    if spec.category == "plate_with_holes" and spec.plate:
                        self._build_plate(doc, spec.plate, logs)
                    elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt:
                        self._build_shaft_or_bolt(doc, spec.shaft_or_bolt, logs)
                    elif spec.category == "v_pulley" and spec.v_pulley:
                        self._build_v_pulley(doc, spec.v_pulley, logs)
                    elif spec.category == "bushing_or_flange" and spec.bushing_or_flange:
                        self._build_bushing_or_flange(doc, spec.bushing_or_flange, logs)
                    elif spec.category == "profile_tube" and spec.profile_tube:
                        self._build_profile_tube(doc, spec.profile_tube, logs)
                    elif custom_script.strip():
                        try:
                            self._run_custom_script(doc, custom_script, logs, source_dxf_path=source_dxf_path)
                        except CustomScriptExecutionError:
                            raise
                        except Exception as exc:
                            raise CustomScriptExecutionError(f"自定义 3D 建模脚本执行失败: {exc}") from exc
                    else:
                        raise ValueError(f"类别 '{spec.category}' 缺少对应参数或自定义 SolidWorks 脚本。")

                    self._apply_material(doc, spec.material)
                    _ = unwrap(doc.EditRebuild3)

                    # Calculate actual 3D mass
                    mass_kg = self._compute_doc_mass_kg(doc)

                    if mass_kg <= 1e-6:
                        zero_msg = "3D 建模结果实体质量为 0（可能草图未闭合、旋转轴错误或特征创建失败），已中止空零件出图。"
                        if spec.category == "custom_script":
                            raise CustomScriptExecutionError(zero_msg)
                        raise RuntimeError(zero_msg)

                    # Populate GB title block custom properties ($PRPSHEET)
                    wt_display = f"{spec.blueprint_weight_kg:g} kg" if spec.blueprint_weight_kg else f"{mass_kg:.2f} kg"
                    dno_prop = dn or sanitize_sw_note_text((preview_tag or "").strip()).strip()
                    mat_prop = sanitize_sw_note_text((spec.material or "").strip()).strip()
                    model_prop = sanitize_sw_note_text((spec.machine_model or self.cfg.machine_model_default or "").strip()).strip()
                    cpm = doc.Extension.CustomPropertyManager("")
                    for k, v in {
                        "代号": dno_prop,
                        "名称": pn,
                        "材料": mat_prop,
                        "零件号": model_prop,
                        "质量": wt_display,
                        "第X张": "1",
                        "共X张": "1",
                        "版本": "A",
                    }.items():
                        self._set_custom_property(cpm, k, sanitize_sw_note_text(str(v)))

                    view_names = self._resolve_model_view_names(doc)

                    # Save part & 3D preview (re-activate doc before PNG export so concurrent UI clicks never hijack snapshot)
                    errs_p = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                    act_title = self._safe_get_doc_title(doc, fallback=doc_title)
                    if act_title:
                        try:
                            self.sw.ActivateDoc3(act_title, False, 0, errs_p)
                        except Exception as exc:
                            logger.debug("ActivateDoc3 on part skipped: %s", exc)
                    if self.cfg.sw_headless_mode:
                        if self.cfg.sw_export_previews_in_headless:
                            try:
                                doc.ShowNamedView2(view_names["iso"], 7)
                                _ = unwrap(doc.ViewZoomtofit2)
                            except Exception as exc:
                                logger.debug("Headless viewport orient skipped: %s", exc)
                    else:
                        doc.ShowNamedView2(view_names["iso"], 7)
                        _ = unwrap(doc.ViewZoomtofit2)

                    self._hide_reference_planes(doc)
                    self._hide_sketches(doc)
                    unconsumed_sketches = self._count_unconsumed_sketches(doc)
                    if unconsumed_sketches > 0:
                        self._hide_unconsumed_sketches(doc)
                    if unconsumed_sketches > 0 and not any("未消耗草图" in ln for ln in logs):
                        emit(f"警告：检测到 {unconsumed_sketches} 个未消耗草图（可能有切除/拉伸未切入实体）")
                    self._save_doc_silent(doc, actual_part_path, logs)
                    doc_title = self._safe_get_doc_title(doc, fallback=doc_title)

                    # Collect bounding box & B-Rep edge orientation BEFORE preview swap & drawing creation
                    bbox_raw_mm = None
                    try:
                        pb = doc.GetPartBox(True)
                        if pb and len(pb) >= 6:
                            bbox_raw_mm = tuple(float(v) * 1000.0 for v in pb[:6])
                            view_names["_bbox_raw_mm"] = bbox_raw_mm
                            view_names["_bbox_mm"] = (
                                abs(pb[3] - pb[0]) * 1000.0,
                                abs(pb[4] - pb[1]) * 1000.0,
                                abs(pb[5] - pb[2]) * 1000.0,
                            )
                    except Exception as exc:
                        logger.debug("GetPartBox skipped: %s", exc)

                    preferred_front_key = self._select_preferred_front_view_key(doc, bbox_raw_mm)
                    view_names["_preferred_front_key"] = preferred_front_key
                    view_names["_brep_circle_axes"] = self._inspect_brep_circle_axes(doc)

                    prev_3d = self._export_preview_png(doc, prev_3d, "3D 模型", logs)
                    if not self.cfg.sw_headless_mode or self.cfg.sw_export_previews_in_headless:
                        try:
                            av_raw = getattr(doc, "ActiveView", None)
                            if av_raw is None:
                                av = None
                            elif callable(getattr(av_raw, "RotateAboutCenter", None)):
                                av = av_raw
                            else:
                                av = self._safe_call_zero_arg(av_raw)
                            if av is not None and callable(getattr(av, "RotateAboutCenter", None)):
                                try:
                                    av.RotateAboutCenter(0.0, math.pi)
                                    try:
                                        _ = unwrap(doc.ViewZoomtofit2)
                                    except Exception as z_exc:
                                        logger.debug("Back-view ViewZoomtofit2 skipped: %s", z_exc)
                                    actual_prev_3d_back = self._export_preview_png(
                                        doc, prev_3d_back, "3D 模型背面", logs
                                    )
                                finally:
                                    try:
                                        doc.ShowNamedView2(view_names["iso"], 7)
                                        _ = unwrap(doc.ViewZoomtofit2)
                                    except Exception as r_exc:
                                        logger.debug("Restore iso view after back preview skipped: %s", r_exc)
                        except Exception as exc:
                            logger.debug("Dual-angle back 3D preview export skipped: %s", exc)
                            logs.append(f"[警告] 导出 3D 背面预览失败（已忽略，不影响 CAD 输出）: {exc}")
                            actual_prev_3d_back = ""

                    # If -Z has richer circular features than +Z, swap PNGs so primary preview shows the machined face
                    if (
                        preferred_front_key == "back"
                        and prev_3d
                        and actual_prev_3d_back
                        and os.path.isfile(prev_3d)
                        and os.path.isfile(actual_prev_3d_back)
                    ):
                        try:
                            swap_tmp = str(prev_dir / f".{base_name}{prev_suffix}_3d_swap.tmp.png")
                            os.replace(prev_3d, swap_tmp)
                            try:
                                os.replace(actual_prev_3d_back, prev_3d)
                            except Exception:
                                os.replace(swap_tmp, prev_3d)
                                raise
                            os.replace(swap_tmp, actual_prev_3d_back)
                            logs.append("已自动优选背面(-Z)作为主视图与主 3D 预览角度")
                        except Exception as exc:
                            logger.debug("Swapping front/back 3D preview PNGs skipped: %s", exc)

                    if step_path:
                        self._save_doc_silent(doc, step_path, logs)
                        emit(f"已导出 3D STEP: {Path(step_path).name}")
                    if need_keep_prt:
                        emit(f"已保存 3D 零件: {Path(actual_part_path).name} (计算质量 {mass_kg:.3f} kg)")
                    else:
                        emit(f"已完成 3D 建模计算 (质量 {mass_kg:.3f} kg，按配置未保留 .SLDPRT)")

                    # Collect feature list before closing part
                    feats = []
                    f = unwrap(doc.FirstFeature)
                    while f is not None:
                        ft = unwrap(f.GetTypeName2)
                        if ft in _TRACKED_SOLID_FEATURE_TYPES:
                            feats.append(f"{f.Name}({ft})")
                        f = unwrap(f.GetNextFeature)
                    view_names["_has_revolve"] = any("(Revolution)" in x for x in feats)

                    # Create GB drawing only if at least one drawing output (.SLDDRW / .pdf / .dwg) is enabled!
                    if need_drw:
                        emit(f"正在生成国标工程图 ({spec.recommended_sheet_size}, {spec.recommended_scale})...")
                        prev_drw = self._create_gb_drawing(
                            actual_part_path, view_names, spec, drw_path, pdf_path, dwg_path, prev_drw, logs
                        )
                    else:
                        emit("按导出类型配置跳过工程图生成（仅输出 3D 模型）。")
                finally:
                    self._safe_close_doc(doc, doc_title)
                    if not need_keep_prt:
                        try:
                            os.remove(actual_part_path)
                        except OSError:
                            pass
        finally:
            self._in_build = False

        return BuildOutput(
            part_path=actual_part_path if need_keep_prt else "",
            step_path=step_path,
            drawing_path=drw_path,
            pdf_path=pdf_path,
            dwg_path=dwg_path,
            preview_3d_path=prev_3d,
            preview_3d_back_path=actual_prev_3d_back,
            preview_drw_path=prev_drw,
            calculated_mass_kg=mass_kg,
            features=feats,
            log_lines=logs,
            failed_boss_count=self._failed_boss_count,
            failed_cut_count=self._failed_cut_count,
            failed_feature_details=list(self._failed_feature_details),
            unconsumed_sketch_count=unconsumed_sketches,
        )

    def rebuild_drawing_only(
        self,
        part_path: str | Path,
        spec: BlueprintSpec,
        out_drw: str | Path,
        out_pdf: str | Path,
        out_dwg: str | Path,
        prev_drw: str | Path,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> BuildOutput:
        """Open an existing .SLDPRT directly and regenerate its 2D engineering drawing without rebuilding 3D."""
        if is_non_part_spec(spec):
            raise NonPartDrawingError(format_non_part_skip_reason(spec))
        part_path_str = str(part_path or "").strip()
        if not part_path_str or not os.path.isfile(part_path_str):
            raise FileNotFoundError(f"未找到已有 3D 零件文件，无法仅重出 2D 工程图: {part_path_str}")

        drw_str = str(out_drw or "").strip()
        pdf_str = str(out_pdf or "").strip()
        dwg_str = str(out_dwg or "").strip()
        prev_drw_str = str(prev_drw or "").strip()
        for out_file in (drw_str, pdf_str, dwg_str, prev_drw_str):
            if out_file:
                Path(out_file).parent.mkdir(parents=True, exist_ok=True)

        self.ensure_connected()
        logs: List[str] = []
        self._active_logs = logs
        self._failed_boss_count = 0
        self._failed_cut_count = 0
        self._failed_feature_details = []
        self._in_build = True

        def emit(msg: str) -> None:
            logs.append(msg)
            if progress_cb:
                progress_cb(msg)

        norm_target = os.path.normcase(os.path.abspath(part_path_str))
        was_already_open = False
        try:
            docs_raw = getattr(self.sw, "GetDocuments", None)
            existing_docs = self._safe_call_zero_arg(docs_raw) if docs_raw is not None else None
            if isinstance(existing_docs, (list, tuple)):
                for d_item in existing_docs:
                    try:
                        p_raw = getattr(d_item, "GetPathName", None)
                        p_val = str(self._safe_call_zero_arg(p_raw) or "") if p_raw is not None else ""
                        if p_val and os.path.normcase(os.path.abspath(p_val)) == norm_target:
                            was_already_open = True
                            break
                    except Exception:
                        continue
            if not was_already_open:
                get_open_fn = getattr(self.sw, "GetOpenDocumentByName", None)
                if callable(get_open_fn):
                    try:
                        open_doc = get_open_fn(part_path_str)
                        if open_doc is not None:
                            was_already_open = True
                    except Exception as exc:
                        logger.debug("GetOpenDocumentByName skipped in rebuild_drawing_only: %s", exc)
        except Exception:
            was_already_open = False

        mass_kg = 0.0
        feats: List[str] = []
        unconsumed_sketches = 0
        actual_drw_png = ""

        try:
            with self._headless_build_guard(logs):
                errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                emit(f"正在打开已有 3D 零件重出 2D 工程图: {Path(part_path_str).name}")
                # swOpenDocOptions_Silent (1) | swOpenDocOptions_ReadOnly (2) = 3
                doc = self.sw.OpenDoc6(part_path_str, 1, 3, "", errs, warns)
                if doc is None:
                    raise RuntimeError(
                        f"SolidWorks 未能打开已有零件文件 (err={getattr(errs, 'value', errs)}): {part_path_str}"
                    )
                try:
                    if int(getattr(warns, "value", 0) or 0) & 128:  # swFileLoadWarning_AlreadyOpen
                        was_already_open = True
                except (TypeError, ValueError):
                    pass
                doc_title = self._safe_get_doc_title(doc, fallback=Path(part_path_str).name)
                try:
                    if not was_already_open:
                        self._hide_reference_planes(doc)
                        self._hide_sketches(doc)
                    unconsumed_sketches = self._count_unconsumed_sketches(doc)
                    if (not was_already_open) and unconsumed_sketches > 0:
                        self._hide_unconsumed_sketches(doc)

                    mass_kg = self._compute_doc_mass_kg(doc)

                    try:
                        f = unwrap(doc.FirstFeature)
                        visited_f: Set[int] = set()
                        iters_f = 0
                        while f is not None and iters_f < 500:
                            if id(f) in visited_f:
                                break
                            visited_f.add(id(f))
                            iters_f += 1
                            ft = self._read_feature_type_name(f)
                            if ft in _TRACKED_SOLID_FEATURE_TYPES:
                                feats.append(f"{self._read_feature_name(f)}({ft})")
                            nxt_attr = getattr(f, "GetNextFeature", None)
                            if nxt_attr is None:
                                break
                            f = unwrap(nxt_attr)
                    except Exception as exc:
                        logger.debug("Feature walk skipped in rebuild_drawing_only: %s", exc)

                    try:
                        view_names = self._resolve_model_view_names(doc)
                    except Exception:
                        view_names = {
                            "front": "*前视",
                            "back": "*后视",
                            "left": "*左视",
                            "right": "*右视",
                            "top": "*上视",
                            "iso": "*等轴测",
                        }
                    view_names["_has_revolve"] = any("(Revolution)" in x for x in feats)
                    bbox_raw_mm = None
                    try:
                        pb = doc.GetPartBox(True)
                        if pb and len(pb) >= 6:
                            bbox_raw_mm = tuple(float(v) * 1000.0 for v in pb[:6])
                            view_names["_bbox_raw_mm"] = bbox_raw_mm
                            view_names["_bbox_mm"] = (
                                abs(pb[3] - pb[0]) * 1000.0,
                                abs(pb[4] - pb[1]) * 1000.0,
                                abs(pb[5] - pb[2]) * 1000.0,
                            )
                    except Exception as exc:
                        logger.debug("GetPartBox skipped in rebuild_drawing_only: %s", exc)
                    view_names["_preferred_front_key"] = self._select_preferred_front_view_key(doc, bbox_raw_mm)
                    view_names["_brep_circle_axes"] = self._inspect_brep_circle_axes(doc)

                    emit(f"正在重新生成国标 2D 工程图 ({spec.recommended_sheet_size}, {spec.recommended_scale})...")
                    actual_drw_png = self._create_gb_drawing(
                        part_path_str,
                        view_names,
                        spec,
                        drw_str,
                        pdf_str,
                        dwg_str,
                        prev_drw_str,
                        logs,
                    )
                finally:
                    if not was_already_open:
                        self._safe_close_doc(doc, doc_title)
        finally:
            self._in_build = False

        return BuildOutput(
            part_path=part_path_str,
            step_path="",
            drawing_path=drw_str if self.cfg.export_slddrw else "",
            pdf_path=pdf_str if self.cfg.export_pdf else "",
            dwg_path=dwg_str if self.cfg.export_dwg else "",
            preview_3d_path="",
            preview_drw_path=actual_drw_png,
            calculated_mass_kg=mass_kg,
            features=feats,
            log_lines=logs,
            failed_boss_count=0,
            failed_cut_count=0,
            failed_feature_details=[],
            unconsumed_sketch_count=unconsumed_sketches,
            drawing_only=True,
        )
