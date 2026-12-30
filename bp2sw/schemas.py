"""Strict Pydantic v2 schemas for Gemini structured output and CAD tasks."""

from __future__ import annotations

from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field


PartCategory = Literal[
    "plate_with_holes",
    "shaft_or_bolt",
    "v_pulley",
    "bushing_or_flange",
    "profile_tube",
    "custom_script",
]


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
        description="Best matching parametric modeling category; use 'custom_script' if geometry cannot be captured by the 5 parametric types."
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


class CustomScriptResponse(BaseModel):
    """Structured response for Gemini-generated custom SolidWorks build script."""

    explanation: str = Field(description="Brief Chinese explanation of modeling steps.")
    python_code: str = Field(
        description=(
            "Pure Python code body (no markdown fences) that builds the active part 'doc' using "
            "provided variables: sw, doc, sm, fm, empty, unwrap, select_plane, find_last_sketch, math."
        )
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
    notes: str = ""

    file_md5: str = ""
    file_size: int = 0
    file_mtime_ns: int = 0
    md5_state: str = ""  # "" | "exact" | "modified" | "new"
    previous_md5: str = ""
    previous_spec_json: str = ""
    previous_custom_script: str = ""

    def get_spec(self) -> Optional[BlueprintSpec]:
        if not self.spec_json.strip():
            return None
        try:
            return BlueprintSpec.model_validate_json(self.spec_json)
        except Exception:
            return None
