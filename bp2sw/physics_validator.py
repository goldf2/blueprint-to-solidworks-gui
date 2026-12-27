"""Physics-based theoretical mass and dimension sanity validation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional

from .schemas import BlueprintSpec


DENSITY_G_CM3 = {
    "HT250": 7.25,
    "HT200": 7.20,
    "QT450": 7.10,
    "QT500": 7.10,
    "Q235": 7.85,
    "45": 7.85,
    "40CR": 7.85,
    "304": 7.93,
    "AL": 2.70,
    "6061": 2.70,
    "BRASS": 8.50,
    "COPPER": 8.96,
}


def estimate_density_g_cm3(material: str) -> float:
    m = (material or "").upper().replace("-", "").replace(" ", "")
    for key, val in DENSITY_G_CM3.items():
        if key in m:
            return val
    if "铸铁" in material:
        return 7.25
    if "铝" in material:
        return 2.70
    if "铜" in material:
        return 8.50
    return 7.85


@dataclass
class ValidationResult:
    estimated_mass_kg: Optional[float]
    mass_diff_pct: Optional[float]
    warnings: List[str]
    ok: bool


def validate_blueprint_spec(spec: BlueprintSpec) -> ValidationResult:
    """Compute theoretical volume/mass and check dimensional consistency before invoking SolidWorks."""
    warnings: List[str] = []
    rho = estimate_density_g_cm3(spec.material)  # g/cm^3 -> kg/dm^3; mm^3 * 1e-6 * rho = kg
    vol_mm3: Optional[float] = None

    if spec.category == "plate_with_holes" and spec.plate:
        p = spec.plate
        if p.length_mm <= 0 or p.width_mm <= 0 or p.thickness_mm <= 0:
            warnings.append("板件长/宽/厚存在非正数。")
        else:
            area = p.length_mm * p.width_mm
            for h in p.holes:
                r_h = h.diameter_mm / 2.0
                area -= math.pi * r_h ** 2
                # Check hole (including radius) stays inside plate bounds
                if p.origin_mode == "bottom_left":
                    if not (r_h < h.x_mm < p.length_mm - r_h and r_h < h.y_mm < p.width_mm - r_h):
                        warnings.append(f"孔 Ø{h.diameter_mm:g} ({h.x_mm}, {h.y_mm}) 超出板件外轮廓或突破板边。")
                else:
                    if not (-p.length_mm / 2 + r_h < h.x_mm < p.length_mm / 2 - r_h and r_h < h.y_mm < p.width_mm - r_h):
                        warnings.append(f"孔 Ø{h.diameter_mm:g} ({h.x_mm}, {h.y_mm}) 超出板件外轮廓或突破板边。")
            for s in p.slots:
                seg_len = math.hypot(s.x2_mm - s.x1_mm, s.y2_mm - s.y1_mm)
                area -= seg_len * s.width_mm + math.pi * (s.width_mm / 2.0) ** 2
            vol_mm3 = max(area, 0.0) * p.thickness_mm

    elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt:
        s = spec.shaft_or_bolt
        sum_len = sum(st.length_mm for st in s.steps)
        if s.total_length_mm > 0 and abs(sum_len - s.total_length_mm) > 0.5:
            warnings.append(f"各轴段长度之和 ({sum_len:.2f}mm) 与总长 ({s.total_length_mm:.2f}mm) 不一致。")
        v = 0.0
        for st in s.steps:
            r_out = st.diameter_mm / 2.0
            r_in = s.bore_diameter_mm / 2.0
            v += math.pi * max(r_out**2 - r_in**2, 0.0) * st.length_mm
        vol_mm3 = v

    elif spec.category == "v_pulley" and spec.v_pulley:
        vp = spec.v_pulley
        if vp.outer_diameter_mm <= vp.pitch_diameter_mm or vp.pitch_diameter_mm <= vp.root_diameter_mm:
            warnings.append("皮带轮外径/基准直径/槽底径大小关系异常（应满足 da > dd > df）。")
        if vp.rim_width_mm > vp.total_width_mm + 0.01:
            warnings.append("皮带轮轮缘宽度大于总宽度。")
        r_out = vp.outer_diameter_mm / 2.0
        r_root = vp.root_diameter_mm / 2.0
        r_pitch = vp.pitch_diameter_mm / 2.0
        r_hub = vp.hub_diameter_mm / 2.0
        r_bore = vp.bore_diameter_mm / 2.0
        hub_ext = max(vp.total_width_mm - vp.rim_width_mm, 0.0)
        v_rim = math.pi * (r_out**2 - r_bore**2) * vp.rim_width_mm
        v_hub = math.pi * max(r_hub**2 - r_bore**2, 0.0) * hub_ext
        # Subtract approximate V-groove volume
        half_ang = math.radians(vp.groove_angle_deg / 2.0)
        w_out = vp.datum_width_mm + 2.0 * (r_out - r_pitch) * math.tan(half_ang)
        w_root = max(vp.datum_width_mm - 2.0 * (r_pitch - r_root) * math.tan(half_ang), 1.0)
        groove_area = 0.5 * (w_out + w_root) * (r_out - r_root)
        r_mid = 0.5 * (r_out + r_root)
        v_grooves = vp.groove_count * groove_area * 2.0 * math.pi * r_mid
        vol_mm3 = max(v_rim + v_hub - v_grooves, 0.0)

    elif spec.category == "bushing_or_flange" and spec.bushing_or_flange:
        bf = spec.bushing_or_flange
        r_out = bf.outer_diameter_mm / 2.0
        r_bore = bf.bore_diameter_mm / 2.0
        r_hub = bf.hub_diameter_mm / 2.0
        flange_len = max(bf.total_length_mm - bf.hub_length_mm, 0.0) if bf.hub_diameter_mm > 0 else bf.total_length_mm
        v = math.pi * max(r_out**2 - r_bore**2, 0.0) * flange_len
        if bf.hub_diameter_mm > 0 and bf.hub_length_mm > 0:
            v += math.pi * max(r_hub**2 - r_bore**2, 0.0) * bf.hub_length_mm
        if bf.bolt_hole_count > 0 and bf.bolt_hole_diameter_mm > 0:
            v -= bf.bolt_hole_count * math.pi * (bf.bolt_hole_diameter_mm / 2.0) ** 2 * flange_len
        vol_mm3 = max(v, 0.0)

    elif spec.category == "profile_tube" and spec.profile_tube:
        pt = spec.profile_tube
        t = pt.wall_thickness_mm
        if pt.profile_type in ("square_tube", "rect_tube"):
            area = pt.width_mm * pt.height_mm - max(pt.width_mm - 2 * t, 0) * max(pt.height_mm - 2 * t, 0)
        elif pt.profile_type == "round_pipe":
            area = math.pi * ((pt.width_mm / 2.0) ** 2 - max(pt.width_mm / 2.0 - t, 0) ** 2)
        else:  # U-channel approximate
            area = pt.width_mm * t + 2 * max(pt.height_mm - t, 0) * t
        vol_mm3 = max(area, 0.0) * pt.length_mm
        if pt.holes:
            wall_mult = 2.0 if pt.profile_type in ("square_tube", "rect_tube", "round_pipe") else 1.0
            for h in pt.holes:
                vol_mm3 -= math.pi * (h.diameter_mm / 2.0) ** 2 * t * wall_mult
            vol_mm3 = max(vol_mm3, 0.0)

    est_mass = round(vol_mm3 * 1e-6 * rho, 3) if vol_mm3 is not None else None
    diff_pct: Optional[float] = None
    if est_mass is not None and spec.blueprint_weight_kg and spec.blueprint_weight_kg > 0:
        diff_pct = round((est_mass - spec.blueprint_weight_kg) / spec.blueprint_weight_kg * 100.0, 1)
        if abs(diff_pct) > 25.0:
            warnings.append(
                f"理论重量 {est_mass:.3f} kg 与蓝图重量 {spec.blueprint_weight_kg:.2f} kg 偏差 {diff_pct:+.1f}%（请复核主尺寸或毛坯重差异）。"
            )

    return ValidationResult(
        estimated_mass_kg=est_mass,
        mass_diff_pct=diff_pct,
        warnings=warnings,
        ok=len(warnings) == 0,
    )
