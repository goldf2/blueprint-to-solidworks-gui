"""Strict Pydantic v2 schemas for Gemini structured output and CAD tasks."""

from __future__ import annotations

import datetime
import json
import math
import os
import re
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from pydantic import BaseModel, Field, field_validator


PartCategory = Literal[
    "plate_with_holes",
    "shaft_or_bolt",
    "v_pulley",
    "bushing_or_flange",
    "profile_tube",
    "custom_script",
    "non_part_drawing",
]

SW_STATUS_SKIPPED: str = "已跳过"

PRESET_DOCUMENT_TAGS: Tuple[str, ...] = (
    "重点件",
    "外购件",
    "标准件",
    "委外加工",
    "已审核",
    "加急",
    "待确认",
)

_NON_PART_CHINESE_KEYWORDS: Tuple[str, ...] = (
    "总装配图",
    "总装图",
    "装配图",
    "部装图",
    "组件图",
    "外形布置图",
    "总布置图",
    "布置图",
    "电气原理图",
    "液压原理图",
    "气动原理图",
    "原理图",
    "电路图",
    "气路图",
    "油路图",
    "接线图",
    "爆炸图",
    "地基图",
    "总图",
    "明细表",
    "物料清单",
    "装箱单",
)

_NON_PART_BOM_RE = re.compile(r"(?<![a-z0-9])bom[\s_-]*(表|清单)", re.IGNORECASE)
_TAG_SPLIT_RE = re.compile(r"[,，;；]+")


def detect_non_part_filename(path_or_name: str) -> Tuple[bool, str]:
    """Fast filename-stem check for unambiguous non-single-part drawings (assemblies, schematics, BOMs).

    Inspects only the file stem (never parent directories) so genuine machined parts such as
    '装配定位销', '总成底座', '油路块', '气路接头', '底板', '接线盒', '接线柱', '爆炸螺栓'
    never false-positive.
    """
    raw = str(path_or_name or "").strip()
    if not raw:
        return False, ""
    base = os.path.basename(raw.replace("\\", "/"))
    stem, _ext = os.path.splitext(base)
    stem = stem.strip()
    if not stem:
        return False, ""

    for kw in _NON_PART_CHINESE_KEYWORDS:
        if kw in stem:
            return True, f"文件名预筛为非零件图（命中规则：{kw}）"

    m_bom = _NON_PART_BOM_RE.search(stem)
    if m_bom:
        matched_label = f"BOM{m_bom.group(1)}"
        return True, f"文件名预筛为非零件图（命中规则：{matched_label}）"

    return False, ""


def normalize_task_tags(raw: object, max_tags: int = 20) -> List[str]:
    """Normalize, trim, deduplicate (preserving order), and cap document tags."""
    items: List[object] = []
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned_str = raw.strip()
        if not cleaned_str:
            return []
        if cleaned_str.startswith("["):
            try:
                parsed = json.loads(cleaned_str)
                if isinstance(parsed, list):
                    items = parsed
                else:
                    items = _TAG_SPLIT_RE.split(cleaned_str)
            except json.JSONDecodeError:
                items = _TAG_SPLIT_RE.split(cleaned_str)
        else:
            items = _TAG_SPLIT_RE.split(cleaned_str)
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []

    out: List[str] = []
    seen: set[str] = set()
    limit = max(1, int(max_tags))
    for elem in items:
        if not isinstance(elem, str):
            continue
        tag = elem.strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
        if len(out) >= limit:
            break
    return out


class HoleSpec(BaseModel):
    """Circular or counterbored hole on a plate/flange/tube face."""

    x_mm: float = Field(description="Center X coordinate in mm (origin at plate center or bottom-left per spec).")
    y_mm: float = Field(description="Center Y coordinate in mm.")
    diameter_mm: float = Field(description="Hole diameter in mm.")
    through_all: bool = Field(default=True, description="True if through hole, False if blind.")
    depth_mm: Optional[float] = Field(default=None, description="Blind hole depth in mm if not through_all.")
    label: Optional[str] = Field(default=None, description="Optional callout such as '5×Ø5.8' or 'M8'.")


class SlotSpec(BaseModel):
    """Straight oblong slot cut through a plate."""

    x1_mm: float = Field(description="Start center X in mm.")
    y1_mm: float = Field(description="Start center Y in mm.")
    x2_mm: float = Field(description="End center X in mm.")
    y2_mm: float = Field(description="End center Y in mm.")
    width_mm: float = Field(description="Slot width (diameter of rounded ends) in mm.")


class PlateSpec(BaseModel):
    """Flat steel plate / baffle / bracket plate with holes, slots, or corner chamfers."""

    length_mm: float = Field(description="Overall length along X in mm.")
    width_mm: float = Field(description="Overall width/height along Y in mm.")
    thickness_mm: float = Field(description="Plate thickness along Z in mm.")
    origin_mode: Literal["center_x_bottom_y", "bottom_left"] = Field(
        default="bottom_left",
        description="Coordinate convention for hole x_mm/y_mm: 'bottom_left' means (0,0) is bottom-left corner; 'center_x_bottom_y' means X=0 is center, Y=0 is bottom edge.",
    )
    corner_chamfer_mm: float = Field(default=0.0, description="Uniform 45-deg corner chamfer in mm (0 if none).")
    corner_fillet_mm: float = Field(default=0.0, description="Uniform corner fillet radius in mm (0 if none).")
    holes: List[HoleSpec] = Field(default_factory=list, description="List of all holes on the plate.")
    slots: List[SlotSpec] = Field(default_factory=list, description="List of oblong slots on the plate.")


class ShaftStepSpec(BaseModel):
    """One cylindrical segment of a stepped shaft / bolt / pin along X."""

    length_mm: float = Field(description="Axial length of this segment in mm.")
    diameter_mm: float = Field(description="Outer diameter of this segment in mm.")
    is_threaded: bool = Field(default=False, description="True if externally threaded.")
    thread_spec: Optional[str] = Field(default=None, description="Thread designation such as 'M20', 'M16x1.5'.")
    thread_minor_dia_mm: Optional[float] = Field(default=None, description="Minor diameter for cosmetic thread in mm.")
    left_chamfer_mm: float = Field(default=0.0, description="45-deg chamfer on left end of this step in mm.")
    right_chamfer_mm: float = Field(default=0.0, description="45-deg chamfer on right end of this step in mm.")
    tolerance: Optional[str] = Field(default=None, description="Diameter tolerance callout e.g. 'h7', '±0.05'.")


class ShaftWrenchFlatSpec(BaseModel):
    """Symmetric two-sided wrench flats machined onto a cylindrical shaft section."""

    x_start_mm: float = Field(description="Start axial X position from left end in mm.")
    x_end_mm: float = Field(description="End axial X position from left end in mm.")
    across_flats_mm: float = Field(description="Distance across the two parallel flats in mm.")
    angle_deg: float = Field(default=0.0, description="Orientation angle around shaft axis in degrees (0 or 90).")


class ShaftEndHolePatternSpec(BaseModel):
    """Axial end-face hole or bolt-circle hole pattern on a shaft end."""

    end: Literal["left", "right"] = Field(default="right", description="Shaft end face ('left' at X=0 or 'right' at X=L).")
    pcd_mm: float = Field(default=0.0, description="Bolt hole pitch circle diameter in mm (0 for centered axial hole).")
    count: int = Field(default=1, description="Number of equally spaced holes.")
    diameter_mm: float = Field(default=6.0, description="Hole diameter in mm.")
    depth_mm: float = Field(default=15.0, description="Blind hole depth in mm.")
    thread_spec: Optional[str] = Field(default=None, description="Optional thread designation such as 'M12x1.75'.")
    start_angle_deg: float = Field(default=0.0, description="Starting angle in degrees for the first hole.")


class ShaftRadialHoleSpec(BaseModel):
    """Radial cross-hole or oil hole drilled perpendicular to the shaft axis."""

    x_mm: float = Field(description="Axial X position from left end in mm.")
    diameter_mm: float = Field(description="Hole diameter in mm.")
    through_all: bool = Field(default=True, description="True if through-all cross hole, False if blind.")
    depth_mm: Optional[float] = Field(default=None, description="Blind depth in mm if not through_all.")
    angle_deg: float = Field(default=0.0, description="Orientation angle around shaft axis in degrees (0 or 90).")


class ShaftOrBoltSpec(BaseModel):
    """Revolved shaft, stud, pin, screw, or stepped spindle."""

    total_length_mm: float = Field(description="Total axial length in mm.")
    steps: List[ShaftStepSpec] = Field(description="Ordered segments from left (X=0) to right.")
    bore_diameter_mm: float = Field(default=0.0, description="Optional axial through-bore diameter in mm (0 if solid).")
    wrench_flats: List[ShaftWrenchFlatSpec] = Field(default_factory=list, description="Optional symmetric wrench flats machined on shaft sections.")
    end_bolt_holes: List[ShaftEndHolePatternSpec] = Field(default_factory=list, description="Optional axial holes or bolt-circle patterns on shaft end faces.")
    radial_holes: List[ShaftRadialHoleSpec] = Field(default_factory=list, description="Optional radial cross-holes or oil holes along the shaft.")


class VPulleySpec(BaseModel):
    """Single- or multi-groove V-belt pulley with hub, bore, and optional keyway."""

    total_width_mm: float = Field(description="Total axial width including protruding hub in mm.")
    rim_width_mm: float = Field(description="Axial width of the grooved rim in mm.")
    hub_side: Literal["left", "right", "both", "none"] = Field(
        default="left", description="Which side the hub protrudes on."
    )
    outer_diameter_mm: float = Field(description="Outer tip diameter da in mm.")
    pitch_diameter_mm: float = Field(description="Datum / pitch diameter dd in mm.")
    root_diameter_mm: float = Field(description="Groove root diameter df in mm.")
    hub_diameter_mm: float = Field(description="Hub outer diameter in mm.")
    bore_diameter_mm: float = Field(description="Center shaft bore diameter in mm.")
    bore_tolerance: str = Field(default="H7", description="Bore tolerance e.g. 'H7'.")
    groove_count: int = Field(default=2, description="Number of V-grooves.")
    groove_angle_deg: float = Field(default=34.0, description="Included V-groove angle in degrees (e.g. 34, 36, 38).")
    groove_angle_tol: str = Field(default="±30'", description="Angle tolerance string.")
    datum_width_mm: float = Field(default=14.0, description="Groove width bd at pitch diameter in mm.")
    groove_pitch_mm: float = Field(default=19.0, description="Center-to-center pitch e between grooves in mm.")
    groove_pitch_tol: str = Field(default="±0.40", description="Pitch tolerance string.")
    right_groove_offset_mm: float = Field(
        default=16.0, description="Distance from rightmost groove centerline to right rim face in mm."
    )
    keyway_width_mm: float = Field(default=0.0, description="Keyway width b in mm (0 if no keyway).")
    keyway_width_tol: str = Field(default="js9", description="Keyway width tolerance e.g. 'js9'.")
    keyway_total_height_mm: float = Field(
        default=0.0,
        description="Total distance from opposite bore wall to keyway top wall (d + t2) in mm, e.g. 31.3.",
    )
    keyway_height_tol: str = Field(default="+0.2/0", description="Keyway depth tolerance string.")


class BushingOrFlangeSpec(BaseModel):
    """Washer, spacer sleeve, bushing, bearing collar, or circular flange."""

    outer_diameter_mm: float = Field(description="Main flange / outer diameter in mm.")
    bore_diameter_mm: float = Field(default=0.0, description="Center bore diameter in mm (0 if blind/solid).")
    total_length_mm: float = Field(description="Total axial length/thickness in mm.")
    hub_diameter_mm: float = Field(default=0.0, description="Optional stepped boss diameter in mm (0 if single cylinder).")
    hub_length_mm: float = Field(default=0.0, description="Length of stepped boss portion in mm.")
    bolt_circle_diameter_mm: float = Field(default=0.0, description="Bolt hole circle diameter PCD in mm (0 if none).")
    bolt_hole_count: int = Field(default=0, description="Number of equally spaced bolt holes on PCD.")
    bolt_hole_diameter_mm: float = Field(default=0.0, description="Diameter of each bolt hole in mm.")
    chamfer_mm: float = Field(default=0.0, description="Optional outer/bore end chamfer in mm.")
    bore_fillet_mm: float = Field(default=0.0, description="Optional bore end fillet radius in mm (0 if none).")
    step_fillet_mm: float = Field(default=0.0, description="Optional fillet radius at flange-to-hub inner step corner in mm (0 if none).")


class ProfileTubeSpec(BaseModel):
    """Square tube, rectangular tube, round pipe, or U-channel cut to length."""

    profile_type: Literal["square_tube", "rect_tube", "round_pipe", "channel"] = Field(
        default="square_tube", description="Cross-section shape."
    )
    width_mm: float = Field(description="Outer section width (or OD for round_pipe) in mm.")
    height_mm: float = Field(description="Outer section height (same as width for square/round) in mm.")
    wall_thickness_mm: float = Field(description="Wall/web thickness in mm.")
    length_mm: float = Field(description="Cut length in mm.")
    holes: List[HoleSpec] = Field(default_factory=list, description="Optional holes along the front face (origin bottom_left).")


class DrawingDimensionItem(BaseModel):
    """Structured 2D engineering drawing dimension/callout annotation item."""

    label: str
    view: str = "front"
    dim_type: str = "linear"
    value_mm: Optional[float] = None
    tolerance: str = ""
    count_prefix: str = ""
    anchor_mm: Optional[Tuple[float, float, float]] = None
    notes: str = ""


class DrawingViewPlan(BaseModel):
    """Recommended orthographic/section view plan for a 2D engineering drawing."""

    need_top_view: bool = False
    need_side_view: bool = True
    need_section_aa: bool = False
    section_axis: str = "vertical"
    section_offset_mm: float = 0.0


def _coerce_drawing_annotations(raw: object) -> List[DrawingDimensionItem]:
    """Defensively parse drawing_annotations, dropping malformed items instead of failing validation."""
    if not isinstance(raw, list):
        return []
    out: List[DrawingDimensionItem] = []
    for item in raw:
        if isinstance(item, DrawingDimensionItem):
            if item.label.strip():
                out.append(item)
            continue
        if not isinstance(item, dict):
            continue
        label_val = item.get("label")
        if not isinstance(label_val, str) or not label_val.strip():
            continue
        cleaned = dict(item)
        cleaned["label"] = label_val.strip()
        anchor = cleaned.get("anchor_mm")
        if anchor is not None:
            if (
                isinstance(anchor, (list, tuple))
                and len(anchor) == 3
                and all(
                    isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(float(c))
                    for c in anchor
                )
            ):
                cleaned["anchor_mm"] = (float(anchor[0]), float(anchor[1]), float(anchor[2]))
            else:
                cleaned["anchor_mm"] = None
        val_mm = cleaned.get("value_mm")
        if val_mm is not None and (
            isinstance(val_mm, bool)
            or not isinstance(val_mm, (int, float))
            or not math.isfinite(float(val_mm))
        ):
            cleaned["value_mm"] = None
        for str_key, default_val in (
            ("view", "front"),
            ("dim_type", "linear"),
            ("tolerance", ""),
            ("count_prefix", ""),
            ("notes", ""),
        ):
            v = cleaned.get(str_key)
            cleaned[str_key] = v.strip() if isinstance(v, str) else default_val
        try:
            out.append(DrawingDimensionItem.model_validate(cleaned))
        except Exception:
            continue
    return out


def _coerce_drawing_views(raw: object) -> Optional[DrawingViewPlan]:
    """Defensively parse drawing_views, returning None if absent or malformed."""
    if raw is None:
        return None
    if isinstance(raw, DrawingViewPlan):
        return raw
    if not isinstance(raw, dict):
        return None
    cleaned = dict(raw)
    offset = cleaned.get("section_offset_mm")
    if offset is not None and (
        isinstance(offset, bool)
        or not isinstance(offset, (int, float))
        or not math.isfinite(float(offset))
    ):
        cleaned["section_offset_mm"] = 0.0
    axis = cleaned.get("section_axis")
    if not isinstance(axis, str) or not axis.strip():
        cleaned["section_axis"] = "vertical"
    else:
        cleaned["section_axis"] = axis.strip().lower()
    try:
        return DrawingViewPlan.model_validate(cleaned)
    except Exception:
        return None


class BlueprintSpec(BaseModel):
    """Complete structured mechanical specification extracted from a blueprint image."""

    rotation_needed_deg: Literal[0, 90, 180, 270] = Field(
        default=0,
        description="Clockwise rotation degrees needed to make the blueprint upright (title block at bottom-right). 0 if already upright.",
    )
    drawing_number: str = Field(description="Drawing / part number from title block, e.g. 'P-1001'.")
    part_name: str = Field(description="Part name in Chinese from title block, e.g. '皮带轮', '挡板', '螺栓'.")
    machine_model: str = Field(default="DEMO-100", description="Machine model from title block, e.g. 'M-100'.")
    material: str = Field(default="Q235-A", description="Material from title block, e.g. 'HT250', 'Q235-A', '45', '40Cr'.")
    blueprint_weight_kg: Optional[float] = Field(default=None, description="Nominal weight in kg shown in title block.")
    default_roughness: str = Field(default="Ra12.5", description="General surface roughness in top-right corner, e.g. 'Ra12.5', 'Ra6.3'.")
    heat_treatment: str = Field(default="", description="Heat treatment or surface finish note e.g. '热处理 T235，发蓝'.")
    technical_notes: List[str] = Field(default_factory=list, description="Technical requirement notes from the drawing.")
    recommended_sheet_size: Literal["A4", "A3"] = Field(default="A4", description="Recommended GB drawing sheet size.")
    recommended_scale: str = Field(default="1:1", description="Recommended drawing scale like '1:1', '1:2', '1:4'.")
    category: PartCategory = Field(
        description=(
            "Best matching parametric modeling category; use 'custom_script' if single-part geometry "
            "cannot be captured by the 5 parametric types; use 'non_part_drawing' for multi-part "
            "assembly, layout, electrical, pneumatic, schematic, or other non-single-part drawings "
            "without single-part manufacturing dimensions."
        )
    )
    confidence: float = Field(default=0.85, ge=0.0, le=1.0, description="Confidence score 0.0-1.0 for dimension reading clarity.")
    warnings: List[str] = Field(default_factory=list, description="Any unclear/ambiguous dimensions or missing views.")

    plate: Optional[PlateSpec] = None
    shaft_or_bolt: Optional[ShaftOrBoltSpec] = None
    v_pulley: Optional[VPulleySpec] = None
    bushing_or_flange: Optional[BushingOrFlangeSpec] = None
    profile_tube: Optional[ProfileTubeSpec] = None
    custom_geometry_summary: Optional[str] = Field(
        default=None,
        description="Detailed geometric description (all coordinates, features, cutouts, views) if category=='custom_script'.",
    )
    non_part_reason: Optional[str] = Field(
        default=None,
        description=(
            "Concise Chinese reason when category=='non_part_drawing' "
            "(e.g., '多零件总装配图，无单一加工尺寸' or '电气控制原理图')."
        ),
    )
    drawing_annotations: List[DrawingDimensionItem] = Field(
        default_factory=list,
        description="Complete list of 2D engineering drawing dimension/hole/thread/chamfer/tolerance annotations extracted from the original blueprint.",
    )
    drawing_views: Optional[DrawingViewPlan] = Field(
        default=None,
        description="Recommended 2D engineering drawing view plan (top view, side view, section A-A).",
    )
    machining_features: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional structured machining summary (blank_type, gear_teeth, gear_module, hole_count, tapped_count, keyway, oil_groove) extracted in the same pass.",
    )

    @field_validator("drawing_annotations", mode="before")
    @classmethod
    def _validate_drawing_annotations(cls, v: object) -> List[DrawingDimensionItem]:
        return _coerce_drawing_annotations(v)

    @field_validator("drawing_views", mode="before")
    @classmethod
    def _validate_drawing_views(cls, v: object) -> Optional[DrawingViewPlan]:
        return _coerce_drawing_views(v)


def is_non_part_spec(spec: Optional[BlueprintSpec]) -> bool:
    """Return True when spec is classified as a non-single-part drawing."""
    return spec is not None and spec.category == "non_part_drawing"


def format_non_part_skip_reason(spec: BlueprintSpec) -> str:
    """Resolve a human-readable skip reason for a non_part_drawing BlueprintSpec."""
    for candidate in (spec.non_part_reason, spec.custom_geometry_summary):
        cleaned = (candidate or "").strip()
        if cleaned:
            return cleaned
    for warn in spec.warnings:
        cleaned = (warn or "").strip()
        if cleaned:
            return cleaned
    return "非单一加工零件图（装配图/原理图/示意图），已跳过 3D 建模"


_VALID_QA_ISSUE_CATEGORIES = frozenset({"geometry_3d", "drawing_2d", "title_block", ""})
_VALID_DEFECT_TYPES = frozenset(
    {"missing_feature", "wrong_dimension", "missing_annotation", "layout_overlap", ""}
)


def _coerce_norm_bbox(val: object) -> Optional[List[int]]:
    """Coerce an untrusted normalized bbox [y1, x1, y2, x2] in [0, 1000], or None if invalid/degenerate."""
    if val is None or val == "" or val == []:
        return None
    if not isinstance(val, (list, tuple)) or len(val) != 4:
        return None
    coords: List[int] = []
    for elem in val:
        if isinstance(elem, bool) or not isinstance(elem, (int, float)):
            return None
        f = float(elem)
        if not math.isfinite(f):
            return None
        coords.append(max(0, min(1000, int(round(f)))))
    y1, x1, y2, x2 = coords
    if y1 > y2:
        y1, y2 = y2, y1
    if x1 > x2:
        x1, x2 = x2, x1
    if (y2 - y1) < 5 or (x2 - x1) < 5:
        return None
    return [y1, x1, y2, x2]


def _coerce_optional_score(val: object) -> Optional[int]:
    """Coerce an untrusted score value to int in [0, 100], or None if absent/invalid."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return max(0, min(100, val))
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return max(0, min(100, int(round(val))))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        if not math.isfinite(f):
            return None
        return max(0, min(100, int(round(f))))
    return None


def _coerce_optional_non_neg_int(val: object) -> Optional[int]:
    """Coerce an untrusted count value to a non-negative int, or None if absent/invalid."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return max(0, int(round(val)))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        if not math.isfinite(f):
            return None
        return max(0, int(round(f)))
    return None


class QAIssue(BaseModel):
    severity: Literal["critical", "warning", "info"]
    description: str
    suggested_fix: str = ""
    category: str = Field(
        default="",
        description="Optional defect category: 'geometry_3d', 'drawing_2d', 'title_block', or ''.",
    )
    bbox_orig: Optional[List[int]] = Field(
        default=None,
        description="原蓝图（扶正后完整图）缺陷区域归一化坐标 [y1, x1, y2, x2] (0-1000)",
    )
    bbox_gen: Optional[List[int]] = Field(
        default=None,
        description="SW 生成工程图/预览对应缺陷区域归一化坐标 [y1, x1, y2, x2] (0-1000)",
    )
    defect_type: str = Field(
        default="",
        description="缺陷类型: 'missing_feature' | 'wrong_dimension' | 'missing_annotation' | 'layout_overlap' | ''",
    )
    source: str = Field(
        default="ai",
        description="标记来源: 'ai' | 'manual'",
    )

    @field_validator("category", mode="before")
    @classmethod
    def _validate_category(cls, v: object) -> str:
        if not isinstance(v, str):
            return ""
        cleaned = v.strip().lower()
        if cleaned in _VALID_QA_ISSUE_CATEGORIES:
            return cleaned
        if any(k in cleaned for k in ("3d", "geom", "solid", "model", "几何", "实体")):
            return "geometry_3d"
        if any(k in cleaned for k in ("title", "标题栏")):
            return "title_block"
        if any(k in cleaned for k in ("2d", "draw", "dim", "annot", "工程图", "标注")):
            return "drawing_2d"
        return ""

    @field_validator("bbox_orig", "bbox_gen", mode="before")
    @classmethod
    def _validate_bbox(cls, v: object) -> Optional[List[int]]:
        return _coerce_norm_bbox(v)

    @field_validator("defect_type", mode="before")
    @classmethod
    def _validate_defect_type(cls, v: object) -> str:
        if not isinstance(v, str):
            return ""
        cleaned = v.strip().lower()
        if cleaned in _VALID_DEFECT_TYPES:
            return cleaned
        if any(k in cleaned for k in ("漏特征", "缺失", "少孔", "漏槽", "倒角", "missing_feature", "missing_feat")):
            return "missing_feature"
        if any(k in cleaned for k in ("漏标", "标注", "missing_annot", "annot")):
            return "missing_annotation"
        if any(k in cleaned for k in ("重叠", "遮挡", "越界", "overlap")):
            return "layout_overlap"
        if any(k in cleaned for k in ("尺寸", "直径", "长度", "公差", "wrong_dim", "dim")):
            return "wrong_dimension"
        return ""

    @field_validator("source", mode="before")
    @classmethod
    def _validate_source(cls, v: object) -> str:
        if isinstance(v, str):
            low = v.strip().lower()
            if "manual" in low or "人工" in low:
                return "manual"
        return "ai"


def format_qa_issues_for_patch(issues: Sequence[QAIssue]) -> str:
    """Format numbered QAIssue items for surgical incremental script patching."""
    sev_map = {"critical": "严重", "warning": "警告", "info": "提示"}
    cat_map = {
        "geometry_3d": "3D几何",
        "drawing_2d": "2D工程图",
        "title_block": "标题栏",
        "": "综合",
    }
    type_map = {
        "missing_feature": "漏特征",
        "wrong_dimension": "尺寸错误",
        "missing_annotation": "漏标",
        "layout_overlap": "重叠",
    }
    lines: List[str] = []
    for idx, iss in enumerate(issues, start=1):
        tags: List[str] = [
            sev_map.get(iss.severity, iss.severity),
            cat_map.get(iss.category, "综合"),
        ]
        if iss.defect_type and iss.defect_type in type_map:
            tags.append(type_map[iss.defect_type])
        if iss.source == "manual":
            tags.append("人工")
        desc = (iss.description or "").strip() or "需按红框区域复核并补修"
        bbox_txt = ""
        if iss.bbox_orig is not None:
            y1, x1, y2, x2 = iss.bbox_orig
            bbox_txt = f" (原图框 [{y1},{x1},{y2},{x2}])"
        fix = (iss.suggested_fix or "").strip()
        line = f"#{idx} [{'|'.join(tags)}] {desc}{bbox_txt}"
        if fix:
            line += f" -> 建议：{fix}"
        lines.append(line)
    return "\n".join(lines).strip()


class QAReport(BaseModel):
    """Visual QA report comparing original scanned blueprint vs generated SolidWorks drawing."""

    passed: bool = Field(description="True if geometry, key dimensions, and title block match the original blueprint cleanly.")
    score: int = Field(ge=0, le=100, description="Overall quality score 0-100.")
    geometry_3d_score: Optional[int] = Field(
        default=None,
        ge=0,
        le=100,
        description="3D 实体几何造型还原度评分 (0-100)",
    )
    drawing_2d_score: Optional[int] = Field(
        default=None,
        ge=0,
        le=100,
        description="2D 国标工程图标注完整性与排版评分 (0-100)",
    )
    orig_dim_count: Optional[int] = Field(
        default=None,
        ge=0,
        description="原始蓝图上的标注总数估算（含尺寸、孔标、粗糙度、倒角）",
    )
    gen_dim_count: Optional[int] = Field(
        default=None,
        ge=0,
        description="SW 生成工程图上已标出的标注总数",
    )
    summary: str = Field(description="Concise Chinese summary of comparison findings.")
    issues: List[QAIssue] = Field(default_factory=list, description="Specific discrepancies or layout overlaps found.")

    @field_validator("geometry_3d_score", "drawing_2d_score", mode="before")
    @classmethod
    def _validate_opt_score(cls, v: object) -> Optional[int]:
        return _coerce_optional_score(v)

    @field_validator("orig_dim_count", "gen_dim_count", mode="before")
    @classmethod
    def _validate_opt_count(cls, v: object) -> Optional[int]:
        return _coerce_optional_non_neg_int(v)


_QA_FAILED_KEYWORDS = ("未通过", "待返工", "返工失败", "质检失败", "QA失败")
_PARAMETRIC_CATEGORIES = frozenset(
    {
        "plate_with_holes",
        "shaft_or_bolt",
        "v_pulley",
        "bushing_or_flange",
        "profile_tube",
    }
)


def is_qa_passed(qa_status: str) -> bool:
    """Return True only when status indicates passed and does not contain negative markers."""
    s = qa_status or ""
    return ("通过" in s) and ("未通过" not in s) and ("失败" not in s)


def is_qa_failed(qa_status: str) -> bool:
    """Return True when status indicates a failed or rework-required visual inspection."""
    s = qa_status or ""
    return any(k in s for k in _QA_FAILED_KEYWORDS)


def is_task_rework_awaiting_qa(task: TaskRecord) -> bool:
    """Return True when a part task finished rework and is awaiting visual QA re-inspection."""
    if is_task_non_part(task):
        return False
    return bool(task.rework_awaiting_qa) or (task.qa_status or "").strip() == "待复检"


def is_task_reworked_unpassed(task: TaskRecord) -> bool:
    """Return True when a part task has rework activity or pending re-check and has not passed QA."""
    if is_task_non_part(task) or is_qa_passed(task.qa_status):
        return False
    return (
        is_task_rework_awaiting_qa(task)
        or int(task.qa_repair_round or 0) > 0
        or int(task.qa_reannotate_round or 0) > 0
        or int(task.rework_fail_count or 0) > 0
    )


def format_qa_rework_feedback(report: QAReport) -> str:
    """Format concise actionable feedback from a failed QAReport for defect-guided script repair."""
    lines: List[str] = []
    summary = (report.summary or "").strip()
    if summary:
        lines.append(f"质检摘要：{summary}")
    for iss in report.issues:
        if iss.severity not in ("critical", "warning"):
            continue
        desc = (iss.description or "").strip()
        fix = (iss.suggested_fix or "").strip()
        if not desc and not fix:
            continue
        line = f"[{iss.severity.upper()}] {desc}"
        if fix:
            line += f" -> 建议：{fix}"
        lines.append(line)
    return "\n".join(lines).strip()


def promote_spec_for_rework(spec: BlueprintSpec, feedback: str) -> BlueprintSpec:
    """Upgrade a parametric template spec to custom_script so AI repair can add missing features."""
    if spec.category == "non_part_drawing":
        return spec
    if spec.category == "custom_script":
        return spec
    if spec.category not in _PARAMETRIC_CATEGORIES:
        return spec

    compact_payload: Dict[str, object] = {
        "prev_category": spec.category,
        "drawing_number": spec.drawing_number,
        "part_name": spec.part_name,
        "material": spec.material,
    }
    if spec.blueprint_weight_kg is not None:
        compact_payload["blueprint_weight_kg"] = spec.blueprint_weight_kg
    if spec.default_roughness:
        compact_payload["default_roughness"] = spec.default_roughness
    if spec.heat_treatment:
        compact_payload["heat_treatment"] = spec.heat_treatment
    sub_attr = {
        "plate_with_holes": "plate",
        "shaft_or_bolt": "shaft_or_bolt",
        "v_pulley": "v_pulley",
        "bushing_or_flange": "bushing_or_flange",
        "profile_tube": "profile_tube",
    }[spec.category]
    sub_obj = getattr(spec, sub_attr, None)
    if sub_obj is not None:
        compact_payload[sub_attr] = sub_obj.model_dump(exclude_none=True)

    compact_json = json.dumps(compact_payload, ensure_ascii=False)
    note_lines = [
        "原模板建模未通过质检，需按质检缺陷意见补齐特征并精确出图。",
        f"原参数规格摘要：{compact_json}",
    ]
    cleaned_fb = (feedback or "").strip()
    if cleaned_fb:
        note_lines.append(f"质检缺陷反馈：{cleaned_fb[:800]}")
    return spec.model_copy(
        update={
            "category": "custom_script",
            "custom_geometry_summary": "\n".join(note_lines),
        }
    )


class CustomScriptResponse(BaseModel):
    """Structured response for Gemini-generated custom SolidWorks build script."""

    explanation: str = Field(description="Brief Chinese explanation of modeling steps.")
    python_code: str = Field(
        description=(
            "Pure Python code body (no markdown fences) that builds the active part 'doc' using "
            "provided variables: sw, doc, sm, fm, empty, unwrap, select_plane, find_last_sketch, math."
        )
    )
    drawing_annotations: List[DrawingDimensionItem] = Field(
        default_factory=list,
        description="Complete list of 2D engineering drawing annotations matching every key callout on the original blueprint.",
    )
    drawing_views: Optional[DrawingViewPlan] = Field(
        default=None,
        description="Recommended 2D engineering drawing view plan (top view, side view, section A-A).",
    )
    machining_features: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional structured machining summary (blank_type, gear_teeth, gear_module, hole_count, tapped_count, keyway, oil_groove) extracted in the same pass.",
    )

    @field_validator("drawing_annotations", mode="before")
    @classmethod
    def _validate_script_drawing_annotations(cls, v: object) -> List[DrawingDimensionItem]:
        return _coerce_drawing_annotations(v)

    @field_validator("drawing_views", mode="before")
    @classmethod
    def _validate_script_drawing_views(cls, v: object) -> Optional[DrawingViewPlan]:
        return _coerce_drawing_views(v)


class ScriptEditOp(BaseModel):
    """Single exact search-and-replace patch operation against the existing base script."""

    search: str = Field(description="原脚本中必须唯一精确匹配的代码片段。")
    replace: str = Field(description="替换后的代码片段。")


class ScriptPatchResponse(BaseModel):
    """Structured response for surgical incremental SolidWorks script patching."""

    explanation: str = Field(description="简短中文说明本次局部补丁修改内容。")
    mode: Literal["append", "edit", "full"] = Field(
        default="append",
        description="补丁模式：优先 'append'（末尾追加缺失特征），局部改尺寸用 'edit'，仅当无法局部修补时用 'full'。",
    )
    append_code: str = Field(
        default="",
        description="mode='append' 或 'edit' 时需追加在脚本末尾的纯 Python 代码（不含 markdown 围栏）。",
    )
    edits: List[ScriptEditOp] = Field(
        default_factory=list,
        description="mode='edit' 时的精确唯一查找替换操作列表。",
    )
    full_python_code: str = Field(
        default="",
        description="仅在 mode='full' 时提供的完整可执行 Python 代码（不含 markdown 围栏）。",
    )
    add_drawing_annotations: List[DrawingDimensionItem] = Field(
        default_factory=list,
        description="需新增补充到 2D 工程图的漏标尺寸/孔标/倒角/公差条目。",
    )
    drawing_views: Optional[DrawingViewPlan] = Field(
        default=None,
        description="如需调整 2D 视图或剖视规划时填写。",
    )

    @field_validator("add_drawing_annotations", mode="before")
    @classmethod
    def _validate_patch_drawing_annotations(cls, v: object) -> List[DrawingDimensionItem]:
        return _coerce_drawing_annotations(v)

    @field_validator("drawing_views", mode="before")
    @classmethod
    def _validate_patch_drawing_views(cls, v: object) -> Optional[DrawingViewPlan]:
        return _coerce_drawing_views(v)


def coerce_non_neg_int(val: object) -> int:
    """Defensively coerce an untrusted value to a non-negative int (rejecting bool, NaN, Inf)."""
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float):
        return max(0, int(val)) if math.isfinite(val) else 0
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        try:
            f = float(s)
        except ValueError:
            return 0
        return max(0, int(f)) if math.isfinite(f) else 0
    return 0


def coerce_non_neg_float(val: object) -> float:
    """Defensively coerce an untrusted value to a finite non-negative float (rejecting bool, NaN, Inf)."""
    if isinstance(val, bool) or val is None:
        return 0.0
    if isinstance(val, (int, float)):
        f = float(val)
        return max(0.0, f) if math.isfinite(f) else 0.0
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0.0
        try:
            f = float(s)
        except ValueError:
            return 0.0
        return max(0.0, f) if math.isfinite(f) else 0.0
    return 0.0


def format_token_count(count: object) -> str:
    """Format token count compactly (e.g. 850, 12.4k, 1.25M)."""
    n = coerce_non_neg_int(count)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000.0:.1f}k"
    return f"{n / 1_000_000.0:.2f}M"


class TokenUsageStats(BaseModel):
    """Per-call or accumulated AI token consumption and elapsed-time statistics."""

    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0
    call_count: int = 0
    duration_sec: float = 0.0
    model_used: str = ""

    @field_validator(
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "cache_read_tokens",
        "total_tokens",
        "call_count",
        mode="before",
    )
    @classmethod
    def _validate_non_neg_int(cls, v: object) -> int:
        return coerce_non_neg_int(v)

    @field_validator("duration_sec", mode="before")
    @classmethod
    def _validate_non_neg_float(cls, v: object) -> float:
        return coerce_non_neg_float(v)

    def resolved_total(self) -> int:
        if self.total_tokens > 0:
            return max(0, self.total_tokens)
        return (
            max(0, self.input_tokens)
            + max(0, self.output_tokens)
            + max(0, self.thinking_tokens)
        )

    def has_usage(self) -> bool:
        return self.resolved_total() > 0 or self.call_count > 0 or self.duration_sec > 0.0

    def merged(self, other: "TokenUsageStats") -> "TokenUsageStats":
        return TokenUsageStats(
            input_tokens=max(0, self.input_tokens) + max(0, other.input_tokens),
            output_tokens=max(0, self.output_tokens) + max(0, other.output_tokens),
            thinking_tokens=max(0, self.thinking_tokens) + max(0, other.thinking_tokens),
            cache_read_tokens=max(0, self.cache_read_tokens) + max(0, other.cache_read_tokens),
            total_tokens=self.resolved_total() + other.resolved_total(),
            call_count=max(0, self.call_count) + max(0, other.call_count),
            duration_sec=round(max(0.0, self.duration_sec) + max(0.0, other.duration_sec), 3),
            model_used=other.model_used or self.model_used,
        )


def _coerce_bool(val: object) -> bool:
    """Defensively coerce booleans, rejecting string 'false'/'0'/'no' as False."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes")
    return bool(val)


REWORK_FAIL_HISTORY_MAX: int = 20
_VALID_REWORK_LAST_KINDS = frozenset({"", "full_rework", "patch_3d", "reannotate_2d"})
_VALID_REWORK_FAIL_KINDS = frozenset(
    {"full_rework", "patch_3d", "reannotate_2d", "sw_fail", "patch_rollback"}
)


def sanitize_rework_last_kind(val: object) -> str:
    """Sanitize rework_last_kind to allowed values or empty string."""
    if not isinstance(val, str):
        return ""
    cleaned = val.strip()
    return cleaned if cleaned in _VALID_REWORK_LAST_KINDS else ""


def coerce_rework_fail_history(
    raw: object,
    max_items: int = REWORK_FAIL_HISTORY_MAX,
) -> List[Dict[str, Any]]:
    """Defensively keep only dict entries, clamped to the latest max_items entries."""
    if not isinstance(raw, (list, tuple)):
        return []
    items = [dict(elem) for elem in raw if isinstance(elem, dict)]
    limit = max(1, int(max_items))
    return items[-limit:]


class ReworkFailureRecord(BaseModel):
    """Compact record of a post-rework failure event for lifetime lesson extraction."""

    at: str = ""
    kind: str = "full_rework"
    qa_score: Optional[int] = None
    qa_3d_score: Optional[int] = None
    qa_2d_score: Optional[int] = None
    model: str = ""
    defect_types: List[str] = Field(default_factory=list)
    summary: str = ""

    @field_validator("kind", mode="before")
    @classmethod
    def _validate_kind(cls, v: object) -> str:
        cleaned = str(v or "").strip() if isinstance(v, str) else ""
        return cleaned if cleaned in _VALID_REWORK_FAIL_KINDS else "full_rework"

    @field_validator("qa_score", "qa_3d_score", "qa_2d_score", mode="before")
    @classmethod
    def _validate_scores(cls, v: object) -> Optional[int]:
        return _coerce_optional_score(v)

    @field_validator("summary", mode="before")
    @classmethod
    def _validate_summary(cls, v: object) -> str:
        return (str(v).strip() if v is not None else "")[:240]


class TaskRecord(BaseModel):
    """Runtime & persisted status record for one blueprint item in the GUI queue."""

    task_id: str
    drawing_number: str = ""
    part_name: str = ""
    material: str = ""
    bom_qty: str = ""
    bom_weight_kg: Optional[float] = None
    image_path: str
    source_path: str = ""
    source_kind: str = "image"  # image | wmf | dwg | dxf | dwf | dwfx | pdf
    source_group: str = ""
    custom_group: str = ""
    tags: List[str] = Field(default_factory=list)
    manual_non_part: bool = False
    dxf_path: str = ""
    part_crop_path: str = ""
    vector_summary: str = ""
    rotation_deg: int = 0  # User/auto clockwise rotation applied to original image

    analyze_status: str = "待识图"
    sw_status: str = "待建模"
    qa_status: str = "未质检"

    spec_json: str = ""
    custom_script: str = ""
    calculated_mass_kg: Optional[float] = None
    mass_diff_pct: Optional[float] = None

    part_path: str = ""
    step_path: str = ""
    drawing_path: str = ""
    pdf_path: str = ""
    dwg_path: str = ""
    preview_3d_path: str = ""
    preview_3d_back_path: str = ""
    preview_drw_path: str = ""
    failed_boss_count: int = 0
    failed_cut_count: int = 0
    unconsumed_sketch_count: int = 0
    qa_score: Optional[int] = None
    qa_3d_score: Optional[int] = None
    qa_2d_score: Optional[int] = None
    qa_orig_dim_count: Optional[int] = None
    qa_gen_dim_count: Optional[int] = None
    qa_issues_json: str = ""
    qa_summary: str = ""
    qa_repair_round: int = 0
    qa_reannotate_round: int = 0
    qa_last_issues: str = ""
    rework_pending: bool = False
    rework_fail_count: int = 0
    rework_fail_history: List[Dict[str, Any]] = Field(default_factory=list)
    rework_awaiting_qa: bool = False
    rework_last_kind: str = ""
    notes: str = ""

    ai_input_tokens: int = 0
    ai_output_tokens: int = 0
    ai_thinking_tokens: int = 0
    ai_cache_read_tokens: int = 0
    ai_total_tokens: int = 0
    ai_call_count: int = 0
    ai_elapsed_sec: float = 0.0
    ai_model_used: str = ""

    file_md5: str = ""
    file_size: int = 0
    file_mtime_ns: int = 0
    md5_state: str = ""  # "" | "exact" | "modified" | "new"
    previous_md5: str = ""
    previous_spec_json: str = ""
    previous_custom_script: str = ""

    @field_validator(
        "qa_repair_round",
        "qa_reannotate_round",
        "rework_fail_count",
        "failed_boss_count",
        "failed_cut_count",
        "unconsumed_sketch_count",
        "ai_input_tokens",
        "ai_output_tokens",
        "ai_thinking_tokens",
        "ai_cache_read_tokens",
        "ai_total_tokens",
        "ai_call_count",
        mode="before",
    )
    @classmethod
    def _validate_ai_int(cls, v: object) -> int:
        return coerce_non_neg_int(v)

    @field_validator("ai_elapsed_sec", mode="before")
    @classmethod
    def _validate_ai_float(cls, v: object) -> float:
        return coerce_non_neg_float(v)

    @field_validator("custom_group", mode="before")
    @classmethod
    def _validate_custom_group(cls, v: object) -> str:
        return v.strip() if isinstance(v, str) else ""

    @field_validator("tags", mode="before")
    @classmethod
    def _validate_tags(cls, v: object) -> List[str]:
        return normalize_task_tags(v, max_tags=20)

    @field_validator("qa_3d_score", "qa_2d_score", mode="before")
    @classmethod
    def _validate_task_opt_score(cls, v: object) -> Optional[int]:
        return _coerce_optional_score(v)

    @field_validator("qa_orig_dim_count", "qa_gen_dim_count", mode="before")
    @classmethod
    def _validate_task_opt_count(cls, v: object) -> Optional[int]:
        return _coerce_optional_non_neg_int(v)

    @field_validator("qa_issues_json", mode="before")
    @classmethod
    def _validate_qa_issues_json(cls, v: object) -> str:
        return v if isinstance(v, str) else ""

    @field_validator("manual_non_part", mode="before")
    @classmethod
    def _validate_manual_non_part(cls, v: object) -> bool:
        return bool(v)

    @field_validator("rework_fail_history", mode="before")
    @classmethod
    def _validate_rework_fail_history(cls, v: object) -> List[Dict[str, Any]]:
        return coerce_rework_fail_history(v, max_items=REWORK_FAIL_HISTORY_MAX)

    @field_validator("rework_awaiting_qa", mode="before")
    @classmethod
    def _validate_rework_awaiting_qa(cls, v: object) -> bool:
        return _coerce_bool(v)

    @field_validator("rework_last_kind", mode="before")
    @classmethod
    def _validate_rework_last_kind(cls, v: object) -> str:
        return sanitize_rework_last_kind(v)

    def effective_group(self) -> str:
        """Return custom_group if set, otherwise fallback to source_group."""
        return (self.custom_group or "").strip() or (self.source_group or "").strip()

    def record_usage(self, usage: Optional[TokenUsageStats], *, reset: bool = False) -> None:
        """Store or accumulate AI token and elapsed-time statistics without clobbering valid counts."""
        if usage is None or not usage.has_usage():
            return
        if reset:
            self.ai_input_tokens = max(0, usage.input_tokens)
            self.ai_output_tokens = max(0, usage.output_tokens)
            self.ai_thinking_tokens = max(0, usage.thinking_tokens)
            self.ai_cache_read_tokens = max(0, usage.cache_read_tokens)
            self.ai_total_tokens = usage.resolved_total()
            self.ai_call_count = max(0, usage.call_count)
            self.ai_elapsed_sec = round(max(0.0, usage.duration_sec), 3)
            self.ai_model_used = usage.model_used
            return
        merged = TokenUsageStats(
            input_tokens=self.ai_input_tokens,
            output_tokens=self.ai_output_tokens,
            thinking_tokens=self.ai_thinking_tokens,
            cache_read_tokens=self.ai_cache_read_tokens,
            total_tokens=self.ai_total_tokens,
            call_count=self.ai_call_count,
            duration_sec=self.ai_elapsed_sec,
            model_used=self.ai_model_used,
        ).merged(usage)
        self.ai_input_tokens = merged.input_tokens
        self.ai_output_tokens = merged.output_tokens
        self.ai_thinking_tokens = merged.thinking_tokens
        self.ai_cache_read_tokens = merged.cache_read_tokens
        self.ai_total_tokens = merged.total_tokens
        self.ai_call_count = merged.call_count
        self.ai_elapsed_sec = merged.duration_sec
        self.ai_model_used = merged.model_used

    def get_spec(self) -> Optional[BlueprintSpec]:
        if not self.spec_json.strip():
            return None
        try:
            return BlueprintSpec.model_validate_json(self.spec_json)
        except Exception:
            return None


def is_task_non_part(task: TaskRecord) -> bool:
    """Return True when task is manually marked non-part or its spec is non_part_drawing."""
    return bool(task.manual_non_part) or is_non_part_spec(task.get_spec())


def task_has_completed_sw_artifacts(task: TaskRecord) -> bool:
    """Return True when at least one exported SolidWorks/drawing artifact exists on disk."""
    return any(
        bool(p) and os.path.exists(p)
        for p in (task.part_path, task.step_path, task.drawing_path, task.pdf_path, task.dwg_path)
    )


def task_is_sw_complete(task: TaskRecord) -> bool:
    """Return True when a task finished SolidWorks modeling and still has artifacts on disk."""
    return task.sw_status == "完成" and task_has_completed_sw_artifacts(task)


def record_task_rework_failure(
    task: TaskRecord,
    *,
    kind: str,
    qa_score: Optional[int] = None,
    qa_3d_score: Optional[int] = None,
    qa_2d_score: Optional[int] = None,
    model: str = "",
    issues: Sequence[QAIssue] = (),
    summary: str = "",
) -> int:
    """Monotonically record a post-rework failure event and clear awaiting-QA flags."""
    task.rework_fail_count = coerce_non_neg_int(task.rework_fail_count) + 1
    defect_types: List[str] = []
    seen_types: set[str] = set()
    for iss in issues:
        dt = (getattr(iss, "defect_type", "") or "").strip()
        if dt and dt not in seen_types:
            seen_types.add(dt)
            defect_types.append(dt)
    entry = ReworkFailureRecord(
        at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        kind=kind,
        qa_score=qa_score,
        qa_3d_score=qa_3d_score,
        qa_2d_score=qa_2d_score,
        model=str(model or "").strip(),
        defect_types=defect_types,
        summary=str(summary or "").strip()[:240],
    ).model_dump()
    history = coerce_rework_fail_history(task.rework_fail_history, max_items=REWORK_FAIL_HISTORY_MAX)
    history.append(entry)
    task.rework_fail_history = history[-REWORK_FAIL_HISTORY_MAX:]
    task.rework_awaiting_qa = False
    task.rework_last_kind = ""
    return task.rework_fail_count
