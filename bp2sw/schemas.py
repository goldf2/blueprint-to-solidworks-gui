"""Strict Pydantic v2 schemas for Gemini structured output and CAD tasks."""

from __future__ import annotations

import json
import math
import os
import re
from typing import Dict, List, Literal, Optional, Tuple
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


class QAIssue(BaseModel):
    severity: Literal["critical", "warning", "info"]
    description: str
    suggested_fix: str = ""


class QAReport(BaseModel):
    """Visual QA report comparing original scanned blueprint vs generated SolidWorks drawing."""

    passed: bool = Field(description="True if geometry, key dimensions, and title block match the original blueprint cleanly.")
    score: int = Field(ge=0, le=100, description="Overall quality score 0-100.")
    summary: str = Field(description="Concise Chinese summary of comparison findings.")
    issues: List[QAIssue] = Field(default_factory=list, description="Specific discrepancies or layout overlaps found.")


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
    preview_drw_path: str = ""
    qa_score: Optional[int] = None
    qa_summary: str = ""
    qa_repair_round: int = 0
    qa_last_issues: str = ""
    rework_pending: bool = False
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

    @field_validator("manual_non_part", mode="before")
    @classmethod
    def _validate_manual_non_part(cls, v: object) -> bool:
        return bool(v)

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
