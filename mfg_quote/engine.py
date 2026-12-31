"""Feature-driven GB/T mechanical process route planner, blank calculator, and project costing engine."""

from __future__ import annotations

import math
from typing import Collection, Dict, List, Optional, Tuple

from mfg_quote.models import (
    AuditFinding,
    PartItem,
    PartReviewOverride,
    ProcessStep,
    ProjectAnalysisResult,
    PurchasedItem,
    ShopRatesConfig,
)
from mfg_quote.scheduler import build_production_schedule


_CUTTING_WORKCENTERS = frozenset({
    "下料切割",
    "车削",
    "铣削/CNC",
    "大型龙门镗铣",
    "钻攻插槽",
    "精密磨削",
})

_CAST_IRON_GRADE_TOKENS = (
    "HT150", "HT200", "HT250", "HT300",
    "QT400", "QT450", "QT500", "QT600",
    "FC150", "FC200", "FC250", "FC300",
    "FCD400", "FCD450", "FCD500", "FCD600", "FCD700",
    "GA350", "GG25", "GGG50",
    "铸铁", "球墨", "灰铁",
)


def _is_cast_iron_part(part: PartItem) -> bool:
    if "铸铁" in (part.category or ""):
        return True
    mat_up = (part.material or "").strip().upper()
    return any(tok in mat_up for tok in _CAST_IRON_GRADE_TOKENS)


def _mins(minutes: float) -> float:
    """Convert shop minutes into hours rounded to 4 decimals (0.1-min round-trip safe)."""
    return round(max(0.0, minutes) / 60.0, 4)


def _round_up_stock(value_mm: float, step: float = 5.0) -> float:
    return math.ceil(value_mm / step) * step


def _batch_clamp_factor(qty: int) -> float:
    """Realistic gang-fixture / CNC bar-feed per-piece efficiency for larger single-set quantities."""
    if qty >= 16:
        return 0.65
    if qty >= 8:
        return 0.78
    if qty >= 4:
        return 0.88
    return 1.0


def compute_blank_spec_and_weight(
    part: PartItem,
    rates: ShopRatesConfig,
) -> Tuple[str, float]:
    """Compute realistic blank specification and single-piece blank mass (kg).

    CRITICAL INVARIANT: For weldment parents, returns ONLY welding consumable mass
    (wire/rod + gas equivalent) so parent + child raw steel is NEVER double-counted.
    """
    eff_wt = part.effective_weight_kg
    if part.is_weldment_parent:
        consumable_kg = round(max(0.15, eff_wt * rates.welding_consumable_ratio), 3)
        spec = f"焊接组合件（子件钢材已分列，仅计焊丝/保护气辅料 ≈{consumable_kg:.2f} kg/件）"
        return spec, consumable_kg

    dims = part.geometry_dims
    ptype = part.part_type or "plate"
    subtype = part.part_subtype or ""
    mat = part.material or "Q235-A"
    mat_preset = rates.resolve_material_preset(mat, part.category, ptype)
    mat_density_g_mm3 = mat_preset.density_g_cm3 * 1e-6

    # 1. Pulley (HT250 sand casting blank)
    if ptype == "pulley":
        od = dims.get("outer_d", 0.0)
        length = dims.get("total_length") or dims.get("rim_width", 0.0)
        bore = dims.get("bore_d", 0.0)
        if od > 0 and length > 0:
            b_od = od + 8.0
            b_len = length + 6.0
            b_bore = max(0.0, bore - 8.0) if bore >= 20.0 else 0.0
            vol_mm3 = math.pi / 4.0 * (b_od**2 - b_bore**2) * b_len
            raw_cyl_wt = vol_mm3 * mat_density_g_mm3
            blank_wt = round(
                max(eff_wt * 1.15, min(raw_cyl_wt, eff_wt * 1.32)),
                3,
            )
            return f"{mat} 砂型铸造毛坯 Ø{b_od:.0f}×{b_len:.0f}", blank_wt

    # 2. Crank disc (42206/01 Ø260×80 stepped forging blank instead of 38kg solid bar)
    if subtype == "crank_disc":
        od = dims.get("outer_d", 260.0)
        length = dims.get("total_length", 80.0)
        blank_wt = round(max(eff_wt * 1.45, 0.5), 3)
        return f"{mat} 自由锻件台阶坯 Ø{od + 10:.0f}×{length + 5:.0f}（估算毛重 {blank_wt:.2f} kg）", blank_wt

    # 3. Thin circular washer / pad (42202/03, 42207)
    if subtype == "washer_disc":
        od = dims.get("outer_d", 0.0)
        length = dims.get("total_length", 0.0)
        if od > 0 and length > 0:
            stock_d = _round_up_stock(od + 2.0, 2.0)
            stock_l = length + 2.0
            cyl_wt = math.pi / 4.0 * (stock_d**2) * stock_l * mat_density_g_mm3
            blank_wt = round(max(eff_wt * 1.25, cyl_wt), 3)
            return f"{mat} 圆钢 Ø{stock_d:.0f} 车切（或 δ{length:.0f} 钢板下料）", blank_wt

    # 4. Short hollow sleeve / flange (42206/02, 42231, 42235, 42239/02)
    if subtype == "bushing_ring":
        od = dims.get("outer_d", 0.0)
        length = dims.get("total_length", 0.0)
        bore = dims.get("bore_d", 0.0)
        if od > 0 and length > 0:
            stock_d = _round_up_stock(od + 4.0, 2.0 if od <= 45.0 else 5.0)
            stock_l = length + 4.0
            if bore >= 35.0:
                inner_d = max(0.0, bore - 8.0)
                tube_wt = math.pi / 4.0 * (stock_d**2 - inner_d**2) * stock_l * mat_density_g_mm3
                blank_wt = round(max(eff_wt * 1.35, tube_wt), 3)
                return f"{mat} 厚壁无缝管/套坯 Ø{stock_d:.0f}×Ø{inner_d:.0f}×{stock_l:.0f}", blank_wt
            cyl_wt = math.pi / 4.0 * (stock_d**2) * stock_l * mat_density_g_mm3
            blank_wt = round(max(eff_wt * 1.20, min(cyl_wt, eff_wt * 2.8 if eff_wt > 0.2 else cyl_wt)), 3)
            return f"{mat} 圆钢 Ø{stock_d:.0f}×{stock_l:.0f}", blank_wt

    # 5. Shaft / Bolt / Stud / Leadscrew (round bar stock)
    if ptype == "shaft_revolve":
        od = dims.get("outer_d", 0.0)
        length = dims.get("total_length", 0.0)
        if od > 0 and length > 0:
            stock_d = _round_up_stock(od + 3.0, 2.0 if od <= 30.0 else 5.0)
            stock_l = length + 4.0
            cyl_wt = math.pi / 4.0 * (stock_d**2) * stock_l * mat_density_g_mm3
            # Cap extreme stepped-head solid bar waste when forging/hex bar is standard
            cap_wt = eff_wt * 2.2 if (od >= 45.0 and eff_wt > 0.5) else cyl_wt
            blank_wt = round(max(eff_wt * 1.12, min(cyl_wt, cap_wt)), 3)
            return f"{mat} 圆钢 Ø{stock_d:.0f}×{stock_l:.0f}", blank_wt

    # 6. Gear / Star Wheel / Spiral Bevel Gear
    if ptype == "gear":
        od = dims.get("outer_d", 0.0)
        thk = dims.get("thickness_mm") or dims.get("height_mm") or dims.get("total_length", 0.0)
        is_cast = _is_cast_iron_part(part)
        if is_cast:
            blank_wt = round(max(eff_wt * 1.25, 0.5), 3)
            if od > 0 and thk > 0:
                return f"{mat} 砂型铸造齿坯 Ø{od + 10:.0f}×{thk + 8:.0f}", blank_wt
            return f"{mat} 砂型铸造齿坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
        if subtype == "spiral_bevel_gear":
            blank_wt = round(max(eff_wt * 1.30, 0.3), 3)
            if od > 0 and thk > 0:
                stock_d = _round_up_stock(od + 8.0, 5.0)
                return f"{mat} 模锻件/圆钢锻坯 Ø{stock_d:.0f}×{thk + 6:.0f}", blank_wt
            return f"{mat} 模锻件齿坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
        if od > 0 and thk > 0:
            stock_d = _round_up_stock(od + 6.0, 5.0)
            stock_t = thk + 3.0
            cyl_wt = math.pi / 4.0 * (stock_d**2) * stock_t * mat_density_g_mm3
            blank_wt = round(max(eff_wt * 1.20, cyl_wt), 3)
            return f"{mat} 圆钢切片/锻坯 Ø{stock_d:.0f}×{stock_t:.0f}", blank_wt

    # 7. Plate / Guide Rail / Slanted Bar / Bent Sheet Bracket (42215, 42212/01, 42239/01, side plates)
    if ptype == "plate":
        lx = dims.get("length_mm", 0.0)
        wy = dims.get("width_mm", 0.0)
        tz = dims.get("thickness_mm", 0.0)
        # Bent sheet-metal bracket (e.g., 42239/01): compute from developed sheet mass, NOT 3D bounding box
        if dims.get("has_bends", 0.0) > 0:
            blank_wt = round(max(eff_wt * 1.18, 0.05), 3)
            if tz > 0:
                return f"{mat} 折弯钢板展开坯 t{tz:.0f}（估算毛重 {blank_wt:.2f} kg）", blank_wt
            return f"{mat} 折弯钢板展开坯（估算毛重 {blank_wt:.2f} kg）", blank_wt

        # Parallelogram slanted bar (42215: 392×30×15, overall_bounding_height=34.64)
        if (
            "horizontal_width_mm" in dims
            and "perpendicular_thickness_mm" in dims
            and lx > 0
        ):
            bl = lx + 8.0
            bw = round(dims.get("overall_bounding_height_mm", wy) + 5.0, 1)
            bt = dims["perpendicular_thickness_mm"] + 3.0
            rect_wt = bl * bw * bt * mat_density_g_mm3
            blank_wt = round(max(eff_wt * 1.25, rect_wt), 3)
            return f"{mat} 扁钢斜切坯 {bt:.0f}×{bw:.0f}×{bl:.0f}", blank_wt

        if lx > 0 and wy > 0 and tz > 0:
            add_xy = 4.0 if tz <= 6.0 else 8.0
            add_z = (
                0.0
                if tz <= 6.0
                else (2.0 if ("0.02" in part.tolerances or "导轨" in part.name or "48HRC" in part.heat_treatment) else 0.0)
            )
            bl = lx + add_xy
            bw = wy + add_xy
            bt = tz + add_z
            rect_wt = bl * bw * bt * mat_density_g_mm3
            # Cap nesting bounding-box waste for irregular / L-shaped plates
            max_nesting = eff_wt * 1.45 if eff_wt > 0.5 else rect_wt
            blank_wt = round(max(eff_wt * 1.05, min(rect_wt, max_nesting)), 3)
            return f"{mat} 钢板/扁钢 t{bt:.0f}×{bl:.0f}×{bw:.0f}", blank_wt

    # 8. Cast Housing / Heavy Bracket / Brake Seat
    if ptype == "cast_housing":
        lx = dims.get("length_mm", 0.0)
        wy = dims.get("width_mm", 0.0)
        hz = dims.get("height_mm") or dims.get("thickness_mm", 0.0)
        blank_wt = round(max(eff_wt * 1.25, 0.5), 3)
        if lx > 0 and wy > 0 and hz > 0:
            return f"{mat} 砂型铸造毛坯 {lx + 12:.0f}×{wy + 12:.0f}×{hz + 12:.0f}", blank_wt
        return f"{mat} 砂型铸造毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt

    # 8b. Slide Plate / Guideway Block
    if ptype == "slide_guide":
        lx = dims.get("length_mm", 0.0)
        wy = dims.get("width_mm", 0.0)
        tz = dims.get("thickness_mm") or dims.get("height_mm", 0.0)
        if _is_cast_iron_part(part):
            blank_wt = round(max(eff_wt * 1.22, 0.5), 3)
            if lx > 0 and wy > 0 and tz > 0:
                return f"{mat} 铸造毛坯 {lx + 10:.0f}×{wy + 10:.0f}×{tz + 8:.0f}", blank_wt
            return f"{mat} 铸造毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
        blank_wt = round(max(eff_wt * 1.18, 0.3), 3)
        if lx > 0 and wy > 0 and tz > 0:
            return f"{mat} 钢板/扁钢坯 {lx + 8:.0f}×{wy + 8:.0f}×{tz + 4:.0f}", blank_wt
        return f"{mat} 锻坯/厚板毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt

    # 8c. Cam / Rocker / Link
    if ptype == "cam_rocker":
        blank_wt = round(max(eff_wt * 1.25, 0.2), 3)
        if _is_cast_iron_part(part):
            return f"{mat} 砂型铸造毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
        return f"{mat} 模锻件/厚板毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt

    # 8d. Housing / Bracket / Split Bearing Pedestal
    if ptype == "housing":
        lx = dims.get("length_mm", 0.0)
        wy = dims.get("width_mm", 0.0)
        tz = dims.get("thickness_mm", 0.0)
        if _is_cast_iron_part(part):
            blank_wt = round(max(eff_wt * 1.25, 0.5), 3)
            if lx > 0 and wy > 0 and tz > 0:
                return f"{mat} 砂型铸造毛坯 {lx + 10:.0f}×{wy + 10:.0f}×{tz + 10:.0f}", blank_wt
            return f"{mat} 砂型铸造毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
        if lx > 0 and wy > 0 and tz > 0:
            bl, bw, bt = lx + 6.0, wy + 6.0, tz + 6.0
            blk_wt = bl * bw * bt * mat_density_g_mm3
            blank_wt = round(max(eff_wt * 1.18, min(blk_wt, eff_wt * 1.85 if eff_wt > 1.0 else blk_wt)), 3)
            return f"{mat} 方坯/厚板 {bl:.0f}×{bw:.0f}×{bt:.0f}", blank_wt

    # 9. Structural Tube / Channel (standard rolled profile cut to length)
    if ptype == "tube":
        length = dims.get("length_mm", 0.0)
        blank_wt = round(max(eff_wt * 1.04, 0.05), 3)
        if length > 0:
            return f"{mat} 定尺锯切 L={length + 5.0:.0f}mm", blank_wt
        return f"{mat} 型材定尺下料（含4%锯口余量）", blank_wt

    # Fallback when geometry dims are genuinely absent
    ratio = rates.resolve_blank_ratio(part.category, ptype, mat)
    blank_wt = round(max(eff_wt * ratio, 0.02), 3)
    if mat_preset.default_blank_form:
        return f"{mat} {mat_preset.default_blank_form}（估算毛重 {blank_wt:.2f} kg）", blank_wt
    if _is_cast_iron_part(part):
        return f"{mat} 砂型铸造毛坯（估算毛重 {blank_wt:.2f} kg）", blank_wt
    if ptype == "shaft_revolve":
        return f"{mat} 圆钢棒料（估算毛重 {blank_wt:.2f} kg）", blank_wt
    return f"{mat} 钢板/型坯下料（估算毛重 {blank_wt:.2f} kg）", blank_wt


def _score_steps(
    steps: List[ProcessStep],
    total_qty: int,
    rates: ShopRatesConfig,
) -> List[ProcessStep]:
    scored: List[ProcessStep] = []
    for idx, st in enumerate(steps, start=1):
        step_no = st.step_no if st.step_no > 0 else idx * 10
        if st.step_type != "inhouse":
            wc_label = "外协热处理" if st.step_type == "subcontract_ht" else "外协表面处理"
            default_eq = "外协热处理炉" if st.step_type == "subcontract_ht" else "外协发蓝槽 / 喷涂线"
            fixed_c = round(st.fixed_cost_rmb, 2) if st.fixed_cost_rmb is not None else round(st.cost_rmb, 2)
            scored.append(
                ProcessStep(
                    step_no=step_no,
                    name=st.name,
                    workcenter=st.workcenter or wc_label,
                    equipment_code=None,
                    equipment=st.equipment or default_eq,
                    description=st.description,
                    step_type=st.step_type,
                    setup_hours=0.0,
                    run_hours_per_unit=0.0,
                    total_hours=0.0,
                    custom_rate_rmb_h=None,
                    fixed_cost_rmb=st.fixed_cost_rmb,
                    cost_rmb=fixed_c,
                )
            )
            continue

        eq_preset = rates.get_equipment(st.equipment_code)
        if eq_preset is not None:
            wc_name = eq_preset.workcenter
            equip_name = eq_preset.name
            eq_code: Optional[str] = eq_preset.code
        else:
            wc = rates.get_workcenter(st.workcenter)
            wc_name = wc.name
            equip_name = st.equipment or wc.equipment_label
            eq_code = None

        tot_h = round(st.setup_hours + st.run_hours_per_unit * total_qty, 4)
        st_synced = ProcessStep(
            step_no=step_no,
            name=st.name,
            workcenter=wc_name,
            equipment_code=eq_code,
            equipment=equip_name,
            description=st.description,
            step_type="inhouse",
            setup_hours=round(st.setup_hours, 4),
            run_hours_per_unit=round(st.run_hours_per_unit, 4),
            total_hours=tot_h,
            custom_rate_rmb_h=st.custom_rate_rmb_h,
            fixed_cost_rmb=None,
            cost_rmb=0.0,
        )
        rate = st_synced.effective_rate(rates)
        st_synced.cost_rmb = round(tot_h * rate, 2)
        scored.append(st_synced)
    return scored


def _needs_precision_grinding(part: PartItem) -> bool:
    if part.has_post_weld_deferred_features and part.part_subtype in ("crank_disc", "bushing_ring", "washer_disc"):
        return False
    # Weldment children whose Ra1.6/Ra3.2 faces are explicitly finished AFTER welding
    if part.parent_drawing_no and part.has_post_weld_deferred_features and not part.heat_treatment:
        return False
    blob = f"{part.tolerances} {part.roughness} {part.heat_treatment} {' '.join(part.tech_notes)}"
    if part.part_type == "pulley":
        return False
    if part.part_type == "shaft_revolve":
        return any(tok in blob for tok in ("Ra1.6", "Ra0.8", "h6", "k6", "js6", "42HRC", "48HRC", "CARB", "HF52", "渗碳", "高频", "外圆磨"))
    if part.part_type == "gear":
        return any(tok in blob for tok in ("Ra1.6", "42HRC", "48HRC", "CARB", "HF52", "渗碳", "高频", "磨"))
    if part.part_type == "plate":
        # 42212/01 has T265 but notes say faces are finished after welding (not ground before welding)
        if part.drawing_no == "42212/01":
            return False
        return any(tok in blob for tok in ("Ra1.6", "Ra0.8", "0.02", "48HRC", "42HRC", "导轨板"))
    return False


def _make_ht_step(step_no: int, part: PartItem) -> ProcessStep:
    ht = part.heat_treatment
    if "去应力" in ht:
        desc = f"焊后整体去应力退火或振动时效，消除焊接残余应力后再进行焊后精加工。"
    elif "48HRC" in ht:
        desc = f"外协整体淬火回火至 ≥48HRC，校验硬度与变形量后转精密磨削。"
    elif "42HRC" in ht:
        desc = f"外协淬火回火至 {ht}（局部/齿部或整体），检验硬度后转精加工。"
    elif "渗碳" in ht:
        desc = f"外协渗碳淬火回火（{ht}），检验渗层深度与表面硬度后转精磨。"
    elif "高频" in ht or "表面淬火" in ht:
        desc = f"外协感应高频表面淬火回火（{ht}），检验硬化层与硬度后转精加工。"
    else:
        desc = f"外协调质处理 {ht}（消除内应力并提高综合力学性能），检验硬度合格后转后续精加工。"
    return ProcessStep(
        step_no=step_no,
        name=f"外协热处理（{ht}）",
        workcenter="外协热处理",
        equipment="外协热处理炉",
        description=desc,
        step_type="subcontract_ht",
    )


def _make_sf_step(step_no: int, part: PartItem) -> ProcessStep:
    sf = part.surface_finish
    if "发蓝" in sf or "发黑" in sf:
        desc = "成品去油清洗后外协碱性发蓝（发黑）防锈处理，浸防锈油检验入库。"
        eq = "外协发蓝槽"
    elif "镀铬" in sf or "硬铬" in sf:
        desc = "精加工表面除油活化后外协镀硬铬，检验铬层厚度与光洁度。"
        eq = "外协电镀硬铬槽"
    elif "镀锌" in sf or "白锌" in sf or "彩锌" in sf:
        desc = "成品酸洗除油后外协电镀白锌/彩锌钝化防锈处理，检验镀层均匀性。"
        eq = "外协电镀锌线"
    elif "喷塑" in sf or "烤漆" in sf:
        desc = "除油磷化后外协静电喷塑烘烤固化，检验膜厚、附着力与外观。"
        eq = "外协静电喷塑线"
    else:
        desc = "焊渣除锈打磨、脱脂清理，喷涂工业防锈底漆及面漆，漆膜干透检验。"
        eq = "喷涂防锈线"
    return ProcessStep(
        step_no=step_no,
        name=f"外协表面处理（{sf}）",
        workcenter="外协表面处理",
        equipment=eq,
        description=desc,
        step_type="subcontract_sf",
    )


def generate_process_route(
    part: PartItem,
    rates: ShopRatesConfig,
) -> List[ProcessStep]:
    """Generate a realistic, feature-driven GB/T process route with ordered subcontract steps."""
    total_qty = part.qty * rates.batch_sets
    if part.custom_override_steps:
        return _score_steps(part.custom_override_steps, total_qty, rates)

    wt = max(part.effective_weight_kg, 0.02)
    dims = part.geometry_dims
    ptype = part.part_type or ("weldment" if part.is_weldment_parent else "plate")
    subtype = part.part_subtype or ""
    remark_blob = f"{part.orig_process_type} {part.orig_remarks} {part.features_summary} {' '.join(part.tech_notes)}"
    clamp_f = _batch_clamp_factor(part.qty)

    mat_preset = (
        None
        if part.is_weldment_parent
        else rates.resolve_material_preset(part.material, part.category, part.part_type)
    )

    steps: List[ProcessStep] = []
    sn = 10

    def add(
        name: str,
        wc: str,
        desc: str,
        setup_m: float,
        run_m: float,
        equip_code: Optional[str] = None,
        equip: str = "",
    ) -> None:
        nonlocal sn
        eq_preset = (
            rates.get_equipment(equip_code)
            if equip_code
            else rates.default_equipment_for_workcenter(wc)
        )
        resolved_code = eq_preset.code if eq_preset is not None else equip_code
        resolved_wc = eq_preset.workcenter if eq_preset is not None else wc
        resolved_equip = equip or (
            eq_preset.name if eq_preset is not None else rates.get_workcenter(wc).equipment_label
        )
        scaled_run_m = (
            round(run_m * mat_preset.machinability_factor, 2)
            if (mat_preset is not None and resolved_wc in _CUTTING_WORKCENTERS)
            else run_m
        )
        steps.append(
            ProcessStep(
                step_no=sn,
                name=name,
                workcenter=resolved_wc,
                equipment_code=resolved_code,
                equipment=resolved_equip,
                description=desc,
                step_type="inhouse",
                setup_hours=_mins(setup_m),
                run_hours_per_unit=_mins(scaled_run_m),
            )
        )
        sn += 10

    def add_ht_if_needed() -> None:
        nonlocal sn
        if part.heat_treatment:
            steps.append(_make_ht_step(sn, part))
            sn += 10

    def add_sf_if_needed() -> None:
        nonlocal sn
        if part.surface_finish:
            steps.append(_make_sf_step(sn, part))
            sn += 10

    # =========================================================================
    # Archetype 1: Weldment Parents (42238, 42206, 42202, 42212~42218, 42236~42239)
    # =========================================================================
    if part.is_weldment_parent or ptype == "weldment":
        if wt >= 150.0:
            # Heavy main frame 42238 (526kg, 17 types / 44 sub-parts)
            add(
                "子件清点、坡口修整与焊接平台工装组对点焊",
                "铆焊",
                f"核对 {part.drawing_no} 全部子件，在大型铆焊平台上定位点焊，严控框架外宽 1220±0.10 及对角线。",
                setup_m=90.0,
                run_m=660.0,
                equip_code="EQ-WELD-CO2",
            )
            add(
                "CO2气保焊分段满焊、校形与焊缝清理打磨",
                "铆焊",
                "对称分段施焊控制热变形，火焰/机械校形并打磨焊渣飞溅，检验焊脚尺寸及连续性。",
                setup_m=30.0,
                run_m=1050.0,
                equip_code="EQ-WELD-CO2",
            )
            add_ht_if_needed()  # 去应力退火 BEFORE gantry milling
            add(
                "焊后大型龙门铣精加工基准面与导轨安装面",
                "大型龙门镗铣",
                "去应力后上龙门铣找正，精铣两侧导轨安装基准面与底板平面，复核外宽 1220±0.10。",
                setup_m=120.0,
                run_m=510.0,
                equip_code="EQ-GANTRY",
            )
            add(
                "焊后复检安装孔系、攻丝倒钝与总检",
                "钻攻插槽",
                "按图复检/配钻导轨与轴承座安装孔系、攻丝清理毛刺并整架检验。",
                setup_m=30.0,
                run_m=150.0,
                equip_code="EQ-DRILL",
            )
            add_sf_if_needed()  # 喷漆/防锈 at end

        elif part.drawing_no == "42206":
            # Precision crank disc weldment (42206/01 + 42206/02, T235 post-weld -> finish bore)
            add(
                "组对 42206/01 与 42206/02、预热 CO2 全周角焊及清渣",
                "铆焊",
                "45钢异位套与曲盘找正点焊，适当预热后施全周 K3 角焊缝，缓冷清渣。",
                setup_m=30.0,
                run_m=55.0,
                equip_code="EQ-WELD-CO2",
            )
            add_ht_if_needed()  # 焊后整体调质 T235 BEFORE finish turning/boring
            add(
                "调质后精车外圆端面并精镗 Ø42H7 / Ø23H7 基准孔",
                "车削",
                "T235 调质后找正精车端面至 Ra3.2，精镗中心孔 Ø42H7(Ra1.6) 及偏心套孔 Ø23H7。",
                setup_m=35.0,
                run_m=80.0,
                equip_code="EQ-LATHE-CNC",
            )
            add(
                "插削 Ø42H7 内孔 12Js9 键槽与倒钝检验",
                "钻攻插槽",
                "插床插削 12Js9 键槽(Ra3.2)，锐边倒钝并检偏心距与平行度。",
                setup_m=20.0,
                run_m=25.0,
                equip_code="EQ-SLOTTER",
            )
            add_sf_if_needed()

        elif part.drawing_no in ("42212", "42213", "42214", "42216", "42217"):
            # Moving & fixed sliding plate weldments (26–36kg, stress relief -> datum A finish mill)
            is_moving = part.drawing_no in ("42212", "42213", "42214")
            add(
                "动/静滑板子件组对定位与 CO2 满焊校形",
                "铆焊",
                f"按图组焊 {part.drawing_no} 主板、滑板头、侧条与接手，A基准面坡口焊满（45钢焊前预热防裂），焊后校平清渣。",
                setup_m=35.0,
                run_m=(165.0 if is_moving else 125.0) * clamp_f,
                equip_code="EQ-WELD-CO2",
            )
            add_ht_if_needed()  # 焊后去应力退火 BEFORE finish milling
            add(
                "焊后CNC/龙门精铣 A 基准面、滑板总厚与外形尺寸",
                "铣削/CNC",
                "去应力后精铣基准A面（无焊接痕）、总厚 30(-0.15/-0.25) 及总宽 1176±0.20，保平面度/平行度。",
                setup_m=45.0,
                run_m=(120.0 if is_moving else 90.0) * clamp_f,
                equip_code="EQ-VMC850",
            )
            if is_moving:
                add(
                    "焊后配钻/攻丝接手安装孔（Ø22销孔、M20/M12/M10）",
                    "钻攻插槽",
                    "按焊合总图定位钻铰接手销孔及攻丝，清除毛刺并平台复检。",
                    setup_m=25.0,
                    run_m=45.0 * clamp_f,
                    equip_code="EQ-DRILL",
                )
            add_sf_if_needed()

        else:
            # Medium & light structural weldments (42202, 42218, 42236, 42237, 42239)
            fit_weld_m = max(35.0, min(180.0, 28.0 + wt * 4.2))
            add(
                "子件组对定位、CO2 气保焊满焊与焊渣清理",
                "铆焊",
                f"在焊接平台上按图组对 {part.drawing_no} 全部子件，控制焊接变形，清理焊渣飞溅。",
                setup_m=25.0,
                run_m=round(fit_weld_m, 1),
                equip_code="EQ-WELD-CO2",
            )
            add_ht_if_needed()
            if part.drawing_no in ("42202", "42218"):
                # Sheet bracket weldments: post-weld drilling/tapping 5×M16 / 10×M10 + light cleanup
                add(
                    "焊后配钻攻丝（5×M16 / 10×M10）及基准面复检",
                    "钻攻插槽",
                    "焊后按总图坐标钻攻圆垫 M16 螺纹孔及支架配作 10×M10 孔系，锐边倒钝检验。",
                    setup_m=25.0,
                    run_m=55.0,
                    equip_code="EQ-DRILL",
                )
            elif part.drawing_no == "42239":
                add(
                    "焊后精镗轴承座 Ø24H7 同轴孔与基准复检",
                    "铣削/CNC",
                    "以支板 A 基准面定位，精镗/复检 Ø24H7 轴承孔同轴度及垂直度。",
                    setup_m=25.0,
                    run_m=45.0,
                    equip_code="EQ-VMC850",
                )
            else:
                # 42236 (1.8kg light guide plate trim), 42237 (13.7kg motor base precision CNC)
                is_light_trim = part.drawing_no == "42236" or wt < 5.0
                add(
                    "焊后铣削安装基准面与修整" if is_light_trim else "焊后CNC精铣安装基准面与修整",
                    "铣削/CNC",
                    f"精铣 {part.name} 安装基准面及导向面至图纸粗糙度与垂直度要求。",
                    setup_m=25.0,
                    run_m=round(max(25.0, min(95.0, 20.0 + wt * 4.0)), 1),
                    equip_code="EQ-MILL-MAN" if is_light_trim else "EQ-VMC850",
                )
                if part.drawing_no == "42237":
                    add(
                        "焊后钻攻 4×M12 调节块螺纹孔",
                        "钻攻插槽",
                        "在焊合后的调节块上钻攻 4×M12 螺纹孔并去毛刺检验。",
                        setup_m=15.0,
                        run_m=25.0,
                        equip_code="EQ-DRILL",
                    )
            add_sf_if_needed()

    # =========================================================================
    # Archetype 2: V-Belt Pulleys (HT250 cast iron, 42021~42024)
    # =========================================================================
    elif ptype == "pulley":
        grooves = int(dims.get("groove_count", 1))
        od = dims.get("outer_d", 100.0)
        bore_d = dims.get("bore_d", 24.0)
        has_keyway = dims.get("keyway_count", 0) > 0
        has_tapped = dims.get("tapped_hole_count", 0) > 0

        turn_run_m = max(35.0, min(195.0, 20.0 + od * 0.24 + grooves * 14.0 + wt * 2.8))
        add(
            f"铸坯清理检验、粗精车端面/外圆/Ø{bore_d:.0f}基准孔及{grooves}槽V形带槽",
            "车削",
            f"检验 HT250 铸坯无气孔裂纹并清飞边，粗精车 Ø{od:.0f} 外圆、端面、Ø{bore_d:.0f} 基准内孔及 {grooves} 槽V带槽（槽面 Ra1.6 样板检验）。",
            setup_m=25.0,
            run_m=round(turn_run_m, 1),
            equip_code="EQ-LATHE-CNC",
        )
        if has_keyway or has_tapped:
            op_parts: List[str] = []
            if has_keyway:
                op_parts.append("插削内孔键槽")
            if has_tapped:
                op_parts.append("钻攻径向紧定螺孔")
            op_name = "、".join(op_parts) + "与锐边倒钝检验"
            slot_run_m = (15.0 if has_keyway else 0.0) + (8.0 if has_tapped else 0.0) + wt * 0.4
            add(
                op_name,
                "钻攻插槽",
                f"按图{op_name}，清除毛刺并检验配合尺寸。",
                setup_m=15.0,
                run_m=round(max(12.0, slot_run_m), 1),
                equip_code="EQ-SLOTTER" if has_keyway else "EQ-DRILL",
            )
        add_sf_if_needed()

    # =========================================================================
    # Archetype 3: Revolve Subtypes (washer_disc, bushing_ring, crank_disc, shaft_revolve)
    # =========================================================================
    elif subtype == "washer_disc":
        od = dims.get("outer_d", 30.0)
        length = dims.get("total_length", 6.0)
        if part.has_post_weld_deferred_features:
            add(
                f"圆钢棒料车外圆 Ø{od:.0f}、平端面并切断（焊后钻攻螺纹）",
                "车削",
                f"棒料装夹车外圆 Ø{od:.0f}、平端面切断至厚 {length:.0f}mm 并倒钝（中心螺纹孔留待焊后加工）。",
                setup_m=10.0,
                run_m=round(3.5 * clamp_f, 1),
                equip_code="EQ-LATHE-MAN",
            )
        else:
            has_csk = dims.get("has_counterbore", 0) > 0 or "沉头" in remark_blob
            desc_extra = "并钻中心通孔及锪沉头锥孔" if has_csk else "并钻中心孔"
            add(
                f"车外圆 Ø{od:.0f}、端面{desc_extra}切断",
                "车削",
                f"圆钢装夹一次车削 Ø{od:.0f}×{length:.0f} 外圆、端面{desc_extra}，切断去毛刺。",
                setup_m=12.0,
                run_m=round((7.5 if has_csk else 4.5) * clamp_f, 1),
                equip_code="EQ-LATHE-MAN",
            )
        add_ht_if_needed()
        add_sf_if_needed()

    elif subtype == "crank_disc":
        # 42206/01 Ø260×80 stepped crank hub pre-weld turning (T235 & finish bore happen on parent 42206)
        od = dims.get("outer_d", 260.0)
        add(
            f"自由锻坯粗车及半精车 Ø{od:.0f} 盘缘、锥腹与中心预孔",
            "车削",
            "找正锻件毛坯，粗车及半精车外圆、锥形腹板、Ø72轮毂及预钻留量中心孔（留焊后调质精镗余量）。",
            setup_m=35.0,
            run_m=95.0,
            equip_code="EQ-LATHE-CNC",
        )
        add(
            "焊前修整焊接坡口与去毛刺检验",
            "车削",
            "车削/倒角偏心套装配定位止口与焊接坡口，清理毛刺待焊入 42206。",
            setup_m=15.0,
            run_m=20.0,
            equip_code="EQ-LATHE-MAN",
        )
        add_ht_if_needed()
        add_sf_if_needed()

    elif subtype == "bushing_ring":
        od = dims.get("outer_d", 50.0)
        length = dims.get("total_length", 30.0)
        bore_d = dims.get("bore_d", 0.0)
        needs_grind = _needs_precision_grinding(part)
        if part.has_post_weld_deferred_features:
            # e.g. 42206/02: turn OD & chamfers only; bore & final face deferred to post-weld
            add(
                f"圆钢棒料车外圆 Ø{od:.0f}、两端倒角并留余量切断",
                "车削",
                f"车削外圆 Ø{od:.0f} 及两端倒角，总长留焊后加工余量切断（焊前不精镗内孔）。",
                setup_m=12.0,
                run_m=round(max(6.0, 4.0 + wt * 8.0), 1),
                equip_code="EQ-LATHE-MAN",
            )
        else:
            if part.heat_treatment:
                add(
                    f"下料与粗车外圆 Ø{od:.0f}、端面及预留内孔",
                    "车削",
                    f"锯切棒料，粗车外圆 Ø{od:.0f}、端面及 Ø{bore_d:.0f} 内孔留精车余量。",
                    setup_m=18.0,
                    run_m=round(max(12.0, 8.0 + wt * 14.0), 1),
                    equip_code="EQ-LATHE-MAN",
                )
                add_ht_if_needed()
                add(
                    f"热后精车基准端面、外圆与 Ø{bore_d:.0f} 配合孔",
                    "车削",
                    f"调质后找正精车端面(Ra3.2)、外圆及内孔至图纸公差并倒角。",
                    setup_m=18.0,
                    run_m=round(max(14.0, 10.0 + wt * 14.0), 1),
                    equip_code="EQ-LATHE-CNC",
                )
            else:
                has_prec_bore = bore_d > 0 and any(
                    tok in f"{part.tolerances} {part.roughness}"
                    for tok in ("H7", "J7", "H8", "Ra1.6", "Ra3.2")
                )
                add(
                    f"下料并粗精车外圆 Ø{od:.0f}、端面与 Ø{bore_d:.0f} 基准内孔",
                    "车削",
                    f"棒料车削外圆 Ø{od:.0f}×{length:.0f}、端面及基准内孔（{part.tolerances or 'GB/T 1804-m'}），倒角去毛刺。",
                    setup_m=20.0,
                    run_m=round(max(18.0, 12.0 + wt * 22.0), 1),
                    equip_code="EQ-LATHE-CNC" if has_prec_bore else "EQ-LATHE-MAN",
                )
            pre_holes = max(0, int(dims.get("hole_count", 0)) - int(dims.get("deferred_hole_count", 0)))
            if pre_holes > 0:
                add(
                    "钻削法兰沉孔/径向螺纹孔及攻丝去毛刺",
                    "钻攻插槽",
                    f"按图钻削并加工孔系（{part.features_summary or '钻攻去毛刺'}），锐边倒钝。",
                    setup_m=12.0,
                    run_m=round(max(8.0, 4.0 + pre_holes * 4.0), 1),
                    equip_code="EQ-DRILL",
                )
            if needs_grind:
                add(
                    "精磨基准内孔/配合外圆至 Ra1.6",
                    "精密磨削",
                    "芯轴定位精磨配合面至图纸粗糙度与同轴度要求。",
                    setup_m=20.0,
                    run_m=round(max(15.0, 10.0 + wt * 15.0), 1),
                    equip_code="EQ-GRIND-CYL",
                )
        add_sf_if_needed()

    elif ptype == "shaft_revolve":
        # Shafts, leadscrews, studs, bolts, threaded sleeves (42203~42210, 42218/02, 42219, 42220, 42233)
        od = dims.get("outer_d", 24.0)
        length = dims.get("total_length", 120.0)
        pre_threads = max(0, int(dims.get("thread_count", 0)) - int(dims.get("deferred_thread_count", 0)))
        has_threads = pre_threads > 0 or (
            any(k in part.name for k in ("螺", "丝")) and not part.has_post_weld_deferred_features
        )
        has_milling = (
            dims.get("keyway_count", 0) > 0
            or "六角" in remark_blob
            or "扁方" in remark_blob
            or "四方" in remark_blob
        )
        pre_holes = max(0, int(dims.get("hole_count", 0)) - int(dims.get("deferred_hole_count", 0)))
        needs_grind = _needs_precision_grinding(part)
        is_small_fastener = wt <= 0.65 and not needs_grind and length <= 240.0

        add(
            "带锯床定尺下料",
            "下料切割",
            f"按毛坯长度成捆锯切 {part.material} 圆钢棒料。",
            setup_m=8.0,
            run_m=round(max(2.0, (1.8 + wt * 3.0) * clamp_f), 1),
            equip_code="EQ-SAW",
        )
        if is_small_fastener and not part.heat_treatment:
            add(
                "数控车削外圆、倒角" + ("及车削螺纹" if has_threads else ""),
                "车削",
                "一次装夹粗精车各外圆、退刀槽、倒角" + ("并车削外螺纹（通止规检验）" if has_threads else "") + "。",
                setup_m=18.0,
                run_m=round(max(10.0, (8.0 + wt * 16.0 + (7.0 if has_threads else 0.0)) * clamp_f), 1),
                equip_code="EQ-LATHE-CNC" if has_threads else "EQ-LATHE-MAN",
            )
        else:
            add(
                "粗车端面、打中心孔与粗车各阶梯外圆",
                "车削",
                "平端面打中心孔，粗车各段外圆留精车/热处理余量。",
                setup_m=18.0,
                run_m=round(max(10.0, (7.0 + wt * 11.0 + length * 0.025) * clamp_f), 1),
                equip_code="EQ-LATHE-MAN",
            )
            if part.heat_treatment and ("T235" in part.heat_treatment or "T265" in part.heat_treatment):
                add_ht_if_needed()  # T235 BEFORE finish turning & thread cutting
            add(
                "精车配合轴颈、退刀槽" + ("及车削精密螺纹" if has_threads else "与倒角"),
                "车削",
                f"精车各轴颈（{part.tolerances or 'GB/T 1804-m'}），车退刀槽、倒角"
                + ("及车削外螺纹（通止规检验）" if has_threads else "")
                + "。",
                setup_m=22.0,
                run_m=round(
                    max(12.0, (9.0 + wt * 13.0 + length * 0.03 + (10.0 if has_threads else 0.0)) * clamp_f),
                    1,
                ),
                equip_code="EQ-LATHE-CNC",
            )
        if has_milling:
            add(
                "铣削键槽 / 六角头 / 扳手扁方",
                "铣削/CNC",
                "分度头/CNC铣削键槽、六角头或对称扁方并去毛刺。",
                setup_m=20.0,
                run_m=round(max(8.0, (6.0 + wt * 5.0 + dims.get("keyway_count", 0) * 6.0) * clamp_f), 1),
                equip_code="EQ-MILL-MAN",
            )
        if pre_holes > 0:
            add(
                "钻削径向锥坑/销孔与去毛刺",
                "钻攻插槽",
                f"按图定位钻削 {pre_holes} 处径向/轴向孔并去毛刺倒钝。",
                setup_m=12.0,
                run_m=round(max(5.0, (4.0 + pre_holes * 3.5) * clamp_f), 1),
                equip_code="EQ-DRILL",
            )
        # Hardening (42HRC/48HRC) happens AFTER turning/milling and BEFORE cylindrical grinding
        if part.heat_treatment and not ("T235" in part.heat_treatment or "T265" in part.heat_treatment):
            add_ht_if_needed()
        if needs_grind:
            add(
                "精密外圆磨削配合轴颈至 Ra1.6",
                "精密磨削",
                f"两顶尖装夹精磨精密配合轴颈至 Ra1.6，保证同轴度与圆柱度公差。",
                setup_m=22.0,
                run_m=round(max(14.0, (10.0 + wt * 11.0) * clamp_f), 1),
                equip_code="EQ-GRIND-CYL",
            )
        if part.surface_finish:
            add_sf_if_needed()
        elif wt >= 0.5 and part.heat_treatment:
            add(
                "螺纹与关键尺寸终检、去毛刺及防锈涂油",
                "装配调试",
                "去毛刺清理铁屑，用通止规/千分尺全检关键轴颈与螺纹尺寸，涂防锈油入库。",
                setup_m=6.0,
                run_m=round(max(6.0, (5.0 + wt * 2.0) * clamp_f), 1),
                equip_code="EQ-ASM",
            )

    # =========================================================================
    # Archetype 4: Gears, Spiral Bevel Gears & Star Wheels
    # =========================================================================
    elif ptype == "gear":
        teeth = int(dims.get("gear_teeth") or dims.get("tooth_count") or 16)
        od = dims.get("outer_d", 100.0)
        is_cast_gear = _is_cast_iron_part(part)
        has_kw = dims.get("keyway_count", 0) > 0 or dims.get("keyway", 0) > 0
        hole_cnt = int(dims.get("hole_count", 0))

        if subtype == "spiral_bevel_gear":
            add(
                "模锻齿坯正火检验与端面基准准备",
                "下料切割",
                f"核验 {part.material} 锻坯材质及余量，清理氧化皮并准备车削装夹基准。",
                setup_m=12.0,
                run_m=round(max(6.0, 5.0 + wt * 2.5), 1),
                equip_code="EQ-SAW",
            )
            add(
                f"粗精车基准端面、内孔及锥面齿坯",
                "车削",
                "粗精车定位端面、基准内孔、外圆及螺旋锥齿锥角面，留渗碳/研齿余量。",
                setup_m=25.0,
                run_m=round(max(24.0, 18.0 + wt * 14.0), 1),
                equip_code="EQ-LATHE-CNC",
            )
            add(
                f"螺旋锥齿轮铣齿加工（{teeth} 齿）",
                "铣削/CNC",
                f"按图参数加工蜗线斜齿/弧齿锥齿轮 {teeth} 齿齿形，检验齿向与啮合印痕。",
                setup_m=45.0,
                run_m=round(max(55.0, 35.0 + teeth * 2.8 + wt * 12.0), 1),
                equip_code="EQ-VMC850",
            )
            add(
                "插削内孔键槽、钻攻紧定孔与齿端倒角去毛刺",
                "钻攻插槽",
                "插削内孔键槽并清理齿端尖边毛刺，加工油孔/紧定孔。" + (f"（含 {hole_cnt} 处孔）" if hole_cnt else ""),
                setup_m=18.0,
                run_m=round(max(16.0, 12.0 + hole_cnt * 3.0 + (12.0 if has_kw else 0.0)), 1),
                equip_code="EQ-SLOTTER" if has_kw else "EQ-DRILL",
            )
            add_ht_if_needed()  # CARB60 carburizing strictly BEFORE finish grinding/lapping
            add(
                "热后精磨内孔端面与配对研齿",
                "精密磨削",
                "渗碳淬火后精磨基准内孔与定位端面至 Ra0.8/Ra1.6，进行齿面研磨配对检查接触区。",
                setup_m=30.0,
                run_m=round(max(30.0, 22.0 + wt * 10.0), 1),
                equip_code="EQ-GRIND-CYL",
            )
            if part.surface_finish:
                add_sf_if_needed()
            else:
                add(
                    "清洗退磁、涂防锈油与终检",
                    "装配调试",
                    "清洗切屑与研磨膏、退磁检测硬度与啮合印痕，涂防锈油包装。",
                    setup_m=8.0,
                    run_m=round(max(10.0, 8.0 + wt * 1.5), 1),
                    equip_code="EQ-ASM",
                )
        elif is_cast_gear:
            add(
                "铸造齿坯清砂检验与时效去应力",
                "下料切割",
                f"检验 {part.material} 铸造齿坯无气孔缩松及夹砂，清理飞边毛刺并自然/振动时效消除铸造应力。",
                setup_m=20.0,
                run_m=round(max(18.0, 10.0 + wt * 0.8), 1),
                equip_code="EQ-SAW",
            )
            add(
                "粗精车端面、齿顶圆外圆及中心基准孔",
                "车削",
                "找正铸坯粗精车双端面、轮毂、齿顶圆及中心基准内孔至图纸公差与同轴度。",
                setup_m=35.0,
                run_m=round(max(45.0, 30.0 + wt * 2.2), 1),
                equip_code="EQ-LATHE-CNC",
            )
            add(
                f"滚齿/插齿粗精加工齿形（{teeth} 齿）",
                "铣削/CNC",
                f"以基准孔及端面定位滚削/插削 {teeth} 齿齿形，检验齿距累积误差与公法线长度。",
                setup_m=45.0,
                run_m=round(max(70.0, 40.0 + teeth * 2.5 + wt * 2.0), 1),
                equip_code="EQ-VMC850",
            )
            add(
                "插削内孔键槽" + ("、钻攻孔系" if hole_cnt > 0 else "") + "与去毛刺",
                "钻攻插槽",
                "插削内孔键槽并检验对称度与槽宽公差，清除齿端锐边毛刺。",
                setup_m=20.0,
                run_m=round(max(22.0, 15.0 + hole_cnt * 3.5 + wt * 0.3), 1),
                equip_code="EQ-SLOTTER",
            )
            add_ht_if_needed()
            add(
                "精磨基准端面与内孔/齿部修研检验",
                "精密磨削",
                "精磨基准内孔及贴合端面保证径跳/端跳，修研齿面毛刺与啮合接触。",
                setup_m=25.0,
                run_m=round(max(28.0, 18.0 + wt * 0.9), 1),
                equip_code="EQ-GRIND-CYL",
            )
            if part.surface_finish:
                add_sf_if_needed()
            else:
                add(
                    "防锈涂装与尺寸终检",
                    "装配调试",
                    "非配合面涂工业防锈底漆、齿面与内孔涂防锈油，全检关键尺寸后入库。",
                    setup_m=10.0,
                    run_m=round(max(14.0, 10.0 + wt * 0.3), 1),
                    equip_code="EQ-ASM",
                )
        else:
            add(
                "带锯床圆钢切片下料",
                "下料切割",
                f"按毛坯厚度锯切 {part.material} 圆钢坯并去毛刺。",
                setup_m=10.0,
                run_m=round(max(4.0, 3.0 + wt * 4.0), 1),
                equip_code="EQ-SAW",
            )
            add(
                f"粗精车端面、Ø{od:.0f}外圆及中心基准孔",
                "车削",
                "车平两侧端面留磨量，精车齿顶圆及中心定位孔至公差。",
                setup_m=20.0,
                run_m=round(max(22.0, 16.0 + wt * 16.0), 1),
                equip_code="EQ-LATHE-CNC",
            )
            add(
                f"CNC分度铣削 {teeth} 齿齿形/V形槽",
                "铣削/CNC",
                f"数控分度铣削 {teeth} 处齿槽，控制分度均匀度及槽形角度。",
                setup_m=30.0,
                run_m=round(max(40.0, 20.0 + teeth * 2.2 + wt * 14.0), 1),
                equip_code="EQ-VMC850",
            )
            add(
                "钻孔攻丝" + ("与插削内孔键槽" if has_kw else "与去毛刺检验"),
                "钻攻插槽",
                "钻削分度圆螺孔/沉孔" + ("并插削内孔键槽" if has_kw else "") + "，清除毛刺。",
                setup_m=15.0,
                run_m=round(max(14.0, 8.0 + max(2, hole_cnt) * 3.5 + (12.0 if has_kw else 0.0)), 1),
                equip_code="EQ-SLOTTER" if has_kw else "EQ-DRILL",
            )
            add_ht_if_needed()  # 42HRC BEFORE finish grinding
            if _needs_precision_grinding(part):
                add(
                    "热处理后精磨贴合端面及基准孔",
                    "精密磨削",
                    "淬火后精磨贴合端面至 Ra3.2/Ra1.6，保证平行度与厚度。",
                    setup_m=20.0,
                    run_m=round(max(20.0, 14.0 + wt * 10.0), 1),
                    equip_code="EQ-GRIND-CYL",
                )
            add_sf_if_needed()

    # =========================================================================
    # Archetype 4b: Cast Housings & Heavy Cast Brackets (FC250, FCD600, etc.)
    # =========================================================================
    elif ptype == "cast_housing":
        use_gantry = wt >= 80.0
        mill_wc = "大型龙门镗铣" if use_gantry else "铣削/CNC"
        mill_eq = "EQ-GANTRY" if use_gantry else "EQ-VMC850"
        hole_cnt = int(dims.get("hole_count", 6))
        has_oil = dims.get("oil_groove", 0.0) > 0
        add(
            "铸件清砂、去飞边毛刺与时效去应力处理",
            "下料切割",
            f"核验 {part.material} 铸坯无裂纹气孔缩松，喷丸清砂去飞边毛刺并时效处理消除铸造内应力。",
            setup_m=25.0,
            run_m=round(max(20.0, 15.0 + wt * 0.45), 1),
            equip_code="EQ-SAW",
        )
        add(
            "粗铣基准底面与各安装面（留精加工余量）",
            mill_wc,
            "找正划线粗铣底面基准、侧面安装面及结合面，留精铣余量 1.5~2.0mm。",
            setup_m=60.0 if use_gantry else 30.0,
            run_m=round(max(45.0, 30.0 + wt * 0.9), 1),
            equip_code=mill_eq,
        )
        add(
            "精铣基准底面、配合台阶" + ("与润滑油槽" if has_oil else "及安装端面"),
            mill_wc,
            "精铣主安装基准面、配合止口/台阶" + ("并铣削润滑油槽" if has_oil else "") + "，保证平面度与垂直度。",
            setup_m=50.0 if use_gantry else 30.0,
            run_m=round(max(45.0, 35.0 + wt * 0.85), 1),
            equip_code=mill_eq,
        )
        add(
            "卧式镗床/CNC 精镗主轴承孔与同轴孔系",
            "铣削/CNC",
            "以底面及侧基准定位粗精镗主孔及同轴孔系至公差，检验同轴度与孔距。",
            setup_m=45.0,
            run_m=round(max(40.0, 30.0 + wt * 0.6), 1),
            equip_code="EQ-BORING",
        )
        add(
            "数控钻孔、锪沉孔与攻丝去毛刺",
            "钻攻插槽",
            f"按图钻削安装孔/销孔/沉孔并攻丝（{max(4, hole_cnt)} 处孔位参考），清理孔口毛刺。",
            setup_m=25.0,
            run_m=round(max(25.0, 15.0 + max(4, hole_cnt) * 4.0 + wt * 0.15), 1),
            equip_code="EQ-DRILL",
        )
        add_ht_if_needed()
        if part.surface_finish:
            add_sf_if_needed()
        else:
            add(
                "防锈底漆涂装与尺寸终检",
                "装配调试",
                "非加工面涂防锈底漆与面漆，加工面涂防锈油保护，检验关键基准尺寸合格入库。",
                setup_m=15.0,
                run_m=round(max(20.0, 15.0 + wt * 0.2), 1),
                equip_code="EQ-ASM",
            )

    # =========================================================================
    # Archetype 4c: Slide Plates & Guideway Blocks (e.g. FCD600 Main Slide Plate)
    # =========================================================================
    elif ptype == "slide_guide":
        use_gantry = wt >= 50.0
        mill_wc = "大型龙门镗铣" if use_gantry else "铣削/CNC"
        mill_eq = "EQ-GANTRY" if use_gantry else "EQ-VMC850"
        hole_cnt = int(dims.get("hole_count", 6))
        is_cast_slide = _is_cast_iron_part(part)
        add(
            "铸坯清砂检验与时效处理" if is_cast_slide else "带锯床/火焰定尺下料",
            "下料切割",
            (
                f"检验 {part.material} 铸坯缺陷，清砂去飞边并进行时效消除内应力。"
                if is_cast_slide
                else f"按毛坯尺寸定尺下料 {part.material} 钢板/扁钢并清理端面毛刺。"
            ),
            setup_m=20.0 if is_cast_slide else 12.0,
            run_m=round(max(16.0, 12.0 + wt * 0.4), 1),
            equip_code="EQ-SAW",
        )
        add(
            "粗铣六面与导轨面（留精加工余量）",
            mill_wc,
            "粗铣大平面、侧面与导轨配合面，留半精/精加工余量 1.5mm。",
            setup_m=50.0 if use_gantry else 25.0,
            run_m=round(max(40.0, 28.0 + wt * 0.85), 1),
            equip_code=mill_eq,
        )
        add(
            "精铣基准面、导向面及压板台阶",
            mill_wc,
            "精铣滑板底面、导向滑动面与压板装配台阶，严控平行度与垂直度。",
            setup_m=45.0 if use_gantry else 28.0,
            run_m=round(max(40.0, 28.0 + wt * 0.8), 1),
            equip_code=mill_eq,
        )
        add(
            "CNC 铣削润滑油槽与定位键槽",
            "铣削/CNC",
            "按图铣削滑动面润滑油槽、T形槽/键槽并修整槽口毛刺。",
            setup_m=25.0,
            run_m=round(max(22.0, 18.0 + wt * 0.25), 1),
            equip_code="EQ-VMC850",
        )
        add(
            "钻孔、锪沉孔与攻丝去毛刺",
            "钻攻插槽",
            f"按图加工安装孔、沉头孔及螺纹孔（{max(4, hole_cnt)} 处孔位参考），清理铁屑倒钝。",
            setup_m=20.0,
            run_m=round(max(18.0, 14.0 + max(4, hole_cnt) * 3.5), 1),
            equip_code="EQ-DRILL",
        )
        add_ht_if_needed()
        add(
            "导轨滑动面精密平面磨削",
            "精密磨削",
            "精密磨削导轨工作面与贴合基准面至 Ra1.6 及平行度要求。",
            setup_m=35.0,
            run_m=round(max(35.0, 25.0 + wt * 0.65), 1),
            equip_code="EQ-GRIND-SURF",
        )
        if part.surface_finish:
            add_sf_if_needed()
        else:
            add(
                "涂防锈油保护与尺寸终检",
                "装配调试",
                "复检导轨平面度/平行度及关键孔距，清理后涂防锈油保护入库。",
                setup_m=10.0,
                run_m=round(max(12.0, 10.0 + wt * 0.15), 1),
                equip_code="EQ-ASM",
            )

    # =========================================================================
    # Archetype 4d: Cams, Rockers & Link Arms
    # =========================================================================
    elif ptype == "cam_rocker":
        hole_cnt = int(dims.get("hole_count", 2))
        has_kw = dims.get("keyway_count", 0) > 0 or dims.get("keyway", 0) > 0
        add(
            "铸坯/锻坯检验与基准准备" if _is_cast_iron_part(part) else "带锯床定尺下料",
            "下料切割",
            f"核验 {part.material} 毛坯余量与外观缺陷，清理飞边毛刺。",
            setup_m=12.0,
            run_m=round(max(6.0, 5.0 + wt * 2.0), 1),
            equip_code="EQ-SAW",
        )
        add(
            "粗铣两端面与基准面",
            "铣削/CNC",
            "粗铣安装基准面与两侧端面，留精加工及磨削余量。",
            setup_m=20.0,
            run_m=round(max(18.0, 14.0 + wt * 6.0), 1),
            equip_code="EQ-MILL-MAN",
        )
        add(
            "CNC 精铣凸轮型面/摇臂轮廓",
            "铣削/CNC",
            "加工中心按轮廓曲线精铣凸轮工作型面或摇臂外形及孔系。",
            setup_m=30.0,
            run_m=round(max(32.0, 24.0 + wt * 8.0), 1),
            equip_code="EQ-VMC850",
        )
        add(
            "钻铰销孔、攻丝" + ("与插键槽" if has_kw else "与去毛刺"),
            "钻攻插槽",
            "钻铰配合销孔并攻丝" + ("，插削内孔键槽" if has_kw else "") + "，清除锐边毛刺。",
            setup_m=16.0,
            run_m=round(max(14.0, 10.0 + max(2, hole_cnt) * 4.0 + (12.0 if has_kw else 0.0)), 1),
            equip_code="EQ-SLOTTER" if has_kw else "EQ-DRILL",
        )
        add_ht_if_needed()
        if part.heat_treatment or any(tok in f"{part.roughness} {part.tolerances}" for tok in ("Ra1.6", "Ra0.8", "H7")):
            add(
                "精密磨削工作型面与配合内孔",
                "精密磨削",
                "热后精磨工作型面/内孔至图纸粗糙度与轮廓度公差。",
                setup_m=25.0,
                run_m=round(max(20.0, 16.0 + wt * 6.0), 1),
                equip_code="EQ-GRIND-CYL",
            )
        if part.surface_finish:
            add_sf_if_needed()
        else:
            add(
                "清洗防锈涂油与终检",
                "装配调试",
                "检验型面轮廓与孔距公差，清洗后涂防锈油入库。",
                setup_m=8.0,
                run_m=round(max(8.0, 6.0 + wt * 1.5), 1),
                equip_code="EQ-ASM",
            )

    # =========================================================================
    # Archetype 5: Housings & Split Bearing Pedestals (42222, 42229, 42230)
    # =========================================================================
    elif ptype == "housing":
        is_split_pair = "42229" in remark_blob or "42230" in remark_blob or "轴承座" in part.name
        add(
            "方钢/厚板带锯下料",
            "下料切割",
            f"按 {part.blank_spec or part.material} 锯切下料并清理氧化皮。",
            setup_m=10.0,
            run_m=round(max(6.0, 4.0 + wt * 2.5), 1),
            equip_code="EQ-SAW",
        )
        add(
            "粗铣六面、基准面与结合分型面",
            "铣削/CNC",
            "铣平安装基准面与分型面，留半精/精加工余量 1.0mm。",
            setup_m=25.0,
            run_m=round(max(25.0, 16.0 + wt * 10.0), 1),
            equip_code="EQ-MILL-MAN",
        )
        add_ht_if_needed()  # T235 BEFORE precision CNC boring/milling
        add(
            "CNC精铣外形轮廓与台阶面",
            "铣削/CNC",
            f"精铣外形轮廓、耳板开档及关键台阶（{part.tolerances or 'GB/T 1804-m'}）。",
            setup_m=30.0,
            run_m=round(max(35.0, 22.0 + wt * 12.0), 1),
            equip_code="EQ-VMC850",
        )
        hole_cnt = int(dims.get("hole_count", 4))
        add(
            "钻沉孔、攻丝" + ("及配铰 Ø10 定位销孔" if is_split_pair else ""),
            "钻攻插槽",
            "钻削安装孔/沉孔、攻丝" + ("，与配对件合装配铰 Ø10 定位销孔" if is_split_pair else "") + "。",
            setup_m=18.0,
            run_m=round(max(18.0, 10.0 + hole_cnt * 3.5), 1),
            equip_code="EQ-DRILL",
        )
        if is_split_pair or "H7" in part.tolerances or "J7" in part.tolerances:
            add(
                "合装精镗轴承主孔 Ø80J7" if is_split_pair else "CNC精镗同轴定位孔 Ø25H7",
                "铣削/CNC",
                "合装拧紧螺栓后精镗主孔至图纸公差与粗糙度，检同轴度/平行度。",
                setup_m=30.0,
                run_m=round(max(35.0, 25.0 + wt * 7.0), 1),
                equip_code="EQ-VMC850",
            )
        add_sf_if_needed()

    # =========================================================================
    # Archetype 6: Structural Tubes & Channels (42238/01~14, 42212/07, 42213/03, 05, 42214/05)
    # =========================================================================
    elif ptype == "tube":
        has_holes = dims.get("hole_count", 0) > 0
        needs_end_face = "±0.15" in remark_blob or "车" in remark_blob or "端面加工" in remark_blob
        add(
            "型材带锯床定尺锯切与去毛刺",
            "下料切割",
            f"按图定尺锯切 {part.material} 型材，控制长度与切口垂直度，清除毛刺。",
            setup_m=8.0,
            run_m=round(max(3.5, (3.0 + wt * 1.4) * clamp_f), 1),
            equip_code="EQ-SAW",
        )
        if needs_end_face:
            is_round_pipe = "管" in part.name and "方" not in part.name and "矩形" not in part.name
            add(
                "铣/车修整两端面保证总长公差 (±0.15mm)",
                "车削" if is_round_pipe else "铣削/CNC",
                "装夹修平两端面至总长公差 ±0.15mm（Ra12.5）并倒钝。",
                setup_m=15.0,
                run_m=round(max(12.0, (10.0 + wt * 2.0) * clamp_f), 1),
                equip_code="EQ-LATHE-MAN" if is_round_pipe else "EQ-MILL-MAN",
            )
        if has_holes:
            hole_cnt = int(dims.get("hole_count", 2))
            add(
                "划线与摇臂钻贯通钻孔去毛刺",
                "钻攻插槽",
                f"按图定位钻削 {hole_cnt} 处通孔并清除管壁内外毛刺。",
                setup_m=12.0,
                run_m=round(max(10.0, (6.0 + hole_cnt * 4.5) * clamp_f), 1),
                equip_code="EQ-DRILL",
            )
        add_sf_if_needed()

    # =========================================================================
    # Archetype 7: Plates, Guide Rails, Slanted Bars & Heavy Side Plates
    # =========================================================================
    else:
        lx = dims.get("length_mm", 0.0)
        wy = dims.get("width_mm", 0.0)
        tz = dims.get("thickness_mm", 0.0)
        hole_cnt = int(dims.get("hole_count", 0))
        pre_holes = max(0, hole_cnt - int(dims.get("deferred_hole_count", 0)))
        tapped_cnt = int(dims.get("tapped_hole_count", 0))
        min_hole_d = dims.get("min_hole_d", 999.0)
        has_cbore = dims.get("has_counterbore", 0) > 0
        has_bends = dims.get("has_bends", 0.0) > 0 or "折弯" in remark_blob

        # Case 7A: 42215 — Parallelogram 40Cr hardened slide head (24 pcs, 392×30×15, ≥48HRC, Ra1.6)
        if part.drawing_no == "42215" or (
            "horizontal_width_mm" in dims and "perpendicular_thickness_mm" in dims
        ):
            add(
                "带锯床成捆定尺锯切 40Cr 扁钢坯",
                "下料切割",
                "按 400mm 长度成捆锯切 40Cr 扁钢毛坯，清理端面毛刺。",
                setup_m=15.0,
                run_m=3.0,
                equip_code="EQ-SAW",
            )
            add(
                "多件夹具 CNC 粗精铣 60° 斜面、宽 30 及两端面（留磨量）",
                "铣削/CNC",
                "工装多件并排装夹，CNC 粗精铣平行四边形 60° 斜面、宽 30 及总长 392，顶斜面与两侧留磨量 0.3mm。",
                setup_m=40.0,
                run_m=20.0,
                equip_code="EQ-VMC850",
            )
            add(
                "钻模成批钻 3×Ø9 通孔与锪 ⌴Ø15↓9 平底沉孔",
                "钻攻插槽",
                "斜面钻模定位，垂直顶斜面钻 3×Ø9 通孔并锪 ⌴Ø15↓9 沉孔，锐边倒钝。",
                setup_m=25.0,
                run_m=7.0,
                equip_code="EQ-DRILL",
            )
            add_ht_if_needed()  # ≥48HRC strictly BEFORE precision grinding!
            add(
                "电磁吸盘多件联磨顶斜面与两侧面至 Ra1.6",
                "精密磨削",
                "淬火后上精密平面磨床电磁吸盘多件联磨顶斜面与两侧面至 Ra1.6、宽 30(-0.15/-0.25)。",
                setup_m=30.0,
                run_m=14.0,
                equip_code="EQ-GRIND-SURF",
            )
            add_sf_if_needed()

        # Case 7B: Large t10 laser-cut frame side plates (42238/04, 42238/15: 1925×748×t10)
        elif part.drawing_no in ("42238/04", "42238/15") or (lx >= 1500.0 and tz <= 12.0 and wt >= 80.0):
            add(
                "数控激光切割五边形外轮廓及 17×Ø11 通孔、去渣校平",
                "下料切割",
                "激光套料一次切割 1925×748×t10 五边形外廓及 17×Ø11 孔系，清除割渣并校平。",
                setup_m=20.0,
                run_m=55.0,
                equip_code="EQ-LASER",
            )
            add(
                "周边修整与配对侧板叠合轮廓复核",
                "铣削/CNC",
                "与配对侧板叠合修整关键装配边至 Ra12.5，保轮廓一致与锐边倒钝。",
                setup_m=25.0,
                run_m=65.0,
                equip_code="EQ-MILL-MAN",
            )
            if tapped_cnt > 0:
                add(
                    f"配钻攻丝 {tapped_cnt}×M10 轴承座安装螺纹孔与孔系复检",
                    "钻攻插槽",
                    "按 42230 轴承座 70×70 方阵钻 Ø8.5 底孔并攻 M10 通丝，复检 17×Ø11 配作孔。",
                    setup_m=15.0,
                    run_m=25.0,
                    equip_code="EQ-DRILL",
                )
            else:
                add(
                    "配对叠钻复检 17×Ø11 阶梯孔组与去毛刺",
                    "钻攻插槽",
                    "复检与 42238/15 配作的 17×Ø11 孔位同轴度，倒钝毛刺。",
                    setup_m=12.0,
                    run_m=18.0,
                    equip_code="EQ-DRILL",
                )
            add_sf_if_needed()

        # Case 7C: Thin sheet / simple laser-cut plates (42201, 42202/01, 42211, 42223, t <= 6mm Q235-A)
        elif (
            0.0 < tz <= 6.0
            and part.material.upper().startswith("Q235")
            and not part.heat_treatment
            and not has_cbore
            and tapped_cnt == 0
            and not has_bends
        ):
            laser_includes_holes = pre_holes > 0 and min_hole_d >= tz
            cut_run_m = max(16.0, min(65.0, 12.0 + wt * 1.8 + dims.get("cutout_count", 0) * 4.0 + (4.0 if lx >= 1000 else 0.0)))
            cut_desc = (
                f"数控激光切割 {part.material} t{tz:.0f} 外轮廓"
                + (f"及 {pre_holes} 处通孔" if laser_includes_holes else "")
                + ("与内部切口" if dims.get("cutout_count", 0) > 0 else "")
                + "，去割渣校平倒钝。"
            )
            add(
                "数控激光切割下料" + ("（含通孔）与去毛刺校平" if laser_includes_holes else "与去毛刺校平"),
                "下料切割",
                cut_desc,
                setup_m=18.0,
                run_m=round(cut_run_m * clamp_f, 1),
                equip_code="EQ-LASER",
            )
            if pre_holes > 0 and not laser_includes_holes:
                add(
                    "钻削小径通孔与锐边倒钝",
                    "钻攻插槽",
                    f"按图钻削 {pre_holes} 处孔并清除毛刺。",
                    setup_m=10.0,
                    run_m=round(max(8.0, pre_holes * 2.5) * clamp_f, 1),
                    equip_code="EQ-DRILL",
                )
            add_sf_if_needed()

        # Case 7D: Precision guide rails (42224~42228: 45 steel, T235/42HRC, Ra1.6, //0.02)
        elif "导轨" in part.name:
            add(
                "带锯床定尺下料",
                "下料切割",
                f"按导轨毛坯长度定尺下料 {part.material} 扁钢/钢板。",
                setup_m=12.0,
                run_m=round(max(4.0, (3.0 + wt * 2.0) * clamp_f), 1),
                equip_code="EQ-SAW",
            )
            add(
                "多件并排 CNC 铣削六面与宽 30（留磨量）",
                "铣削/CNC",
                "粗精铣导轨板大平面及两侧导向面，留磨削余量 0.3mm。",
                setup_m=25.0,
                run_m=round(max(18.0, (14.0 + wt * 10.0) * clamp_f), 1),
                equip_code="EQ-VMC850",
            )
            if pre_holes > 0 or tapped_cnt > 0:
                add(
                    "钻削沉头孔/攻丝与锐边倒钝",
                    "钻攻插槽",
                    f"钻削安装通孔、沉孔及攻丝（{part.features_summary or '按图钻攻'}），清除毛刺。",
                    setup_m=15.0,
                    run_m=round(max(10.0, (6.0 + pre_holes * 2.2 + tapped_cnt * 2.0) * clamp_f), 1),
                    equip_code="EQ-DRILL",
                )
            add_ht_if_needed()  # T235 / ≥42HRC BEFORE precision grinding
            add(
                "精密平面磨床多件联磨导向面至 Ra1.6 (//0.02)",
                "精密磨削",
                "热处理后磁力吸盘联磨两导向窄侧面至宽 30±0.05、Ra1.6、平行度 0.02。",
                setup_m=25.0,
                run_m=round(max(20.0, (14.0 + wt * 11.0) * clamp_f), 1),
                equip_code="EQ-GRIND-SURF",
            )
            add_sf_if_needed()

        # Case 7E: General machined plates, bent brackets, thick steel blocks (42212/01, 42202/02, 42238/03, 42239/01, etc.)
        else:
            is_thick_heavy = wt >= 40.0 and tz >= 20.0
            is_laser_sheet = (
                0.0 < tz <= 16.0
                and not is_thick_heavy
                and (
                    has_bends
                    or wy >= 120.0
                    or dims.get("cutout_count", 0) > 0
                    or ("钢板" in part.blank_spec and tz <= 12.0)
                )
            )
            needs_milling = (
                is_thick_heavy
                or part.material.upper() in ("45", "40CR")
                or "铣" in remark_blob
                or "槽" in remark_blob
                or "台阶" in remark_blob
                or "滑板头" in part.name
                or "接手" in part.name
                or tz >= 15.0
                or dims.get("cutout_count", 0) > 0
            )
            add(
                "数控激光切割下料" if is_laser_sheet else "带锯床定尺下料",
                "下料切割",
                f"按排料尺寸下料 {part.material} 钢板/扁钢，清理割渣并校平。",
                setup_m=15.0 if is_thick_heavy else 10.0,
                run_m=round(max(5.0, min(55.0, (4.0 + wt * 0.9) * clamp_f)), 1),
                equip_code="EQ-LASER" if is_laser_sheet else "EQ-SAW",
            )
            if has_bends:
                add(
                    "数控折弯成形",
                    "下料切割",
                    "按展开线在数控折弯机上折弯成形，校验折弯角度与外形尺寸。",
                    setup_m=18.0,
                    run_m=15.0,
                    equip_code="EQ-BEND",
                )
            if needs_milling:
                wc_mill = "铣削/CNC"
                mill_run_m = max(14.0, min(115.0, (12.0 + wt * (1.8 if wt > 20 else 6.0)) * clamp_f))
                is_cnc_profile = (
                    part.drawing_no == "42212/01"
                    or part.material.upper() in ("45", "40CR")
                    or "槽" in remark_blob
                    or "台阶" in remark_blob
                    or "精铣" in remark_blob
                    or "滑板头" in part.name
                    or "接手" in part.name
                )
                if part.drawing_no == "42212/01":
                    mill_desc = "粗铣及半精铣 60° 顶斜面、前后侧面及两端面（留焊后精加工余量，调质 T265 前成型）。"
                    mill_run_m = 42.0 * clamp_f
                else:
                    mill_desc = f"铣削 {part.name} 基准面、台阶/周边轮廓及倒角（{part.tolerances or 'GB/T 1804-m'}）。"
                add(
                    "CNC 铣削平面、斜面与轮廓台阶" if is_cnc_profile else "铣削平面与周边修整",
                    wc_mill,
                    mill_desc,
                    setup_m=30.0 if is_thick_heavy else 20.0,
                    run_m=round(mill_run_m, 1),
                    equip_code="EQ-VMC850" if is_cnc_profile else "EQ-MILL-MAN",
                )
            if (pre_holes > 0 or tapped_cnt > 0) and not (
                part.has_post_weld_deferred_features and pre_holes == 0 and tapped_cnt == 0
            ):
                add(
                    "钻孔、沉孔/攻丝与锐边倒钝",
                    "钻攻插槽",
                    f"加工焊前孔系（{part.features_summary or '按图钻攻'}），清除毛刺。",
                    setup_m=12.0,
                    run_m=round(max(8.0, (5.0 + pre_holes * 2.5 + tapped_cnt * 2.5) * clamp_f), 1),
                    equip_code="EQ-DRILL",
                )
            add_ht_if_needed()
            if _needs_precision_grinding(part):
                add(
                    "热处理后精密平面磨削",
                    "精密磨削",
                    "热处理后精磨基准面/工作面至 Ra1.6，保证平面度与平行度。",
                    setup_m=22.0,
                    run_m=round(max(18.0, (14.0 + wt * 6.0) * clamp_f), 1),
                    equip_code="EQ-GRIND-SURF",
                )
            add_sf_if_needed()

    if mat_preset is not None and steps:
        if mat_preset.default_pre_process:
            pre_step = next(
                (s for s in steps if s.step_type == "inhouse" and s.workcenter == "下料切割"),
                next((s for s in steps if s.step_type == "inhouse"), None),
            )
            if pre_step is not None and mat_preset.default_pre_process not in pre_step.description:
                pre_step.description = (
                    f"{pre_step.description}（备料基准：{mat_preset.default_pre_process}）"
                )
        if mat_preset.base_machining_notes:
            mach_step = next(
                (
                    s
                    for s in steps
                    if s.step_type == "inhouse"
                    and s.workcenter in ("车削", "铣削/CNC", "大型龙门镗铣", "精密磨削", "钻攻插槽")
                ),
                next((s for s in steps if s.step_type == "inhouse"), None),
            )
            if mach_step is not None and mat_preset.base_machining_notes not in mach_step.description:
                mach_step.description = (
                    f"{mach_step.description}【材料基础加工要点】{mat_preset.base_machining_notes}"
                )

    return _score_steps(steps, total_qty, rates)


def _compute_raw_treatment_costs(
    part: PartItem,
    total_qty: int,
    rates: ShopRatesConfig,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Return raw (pre-batch-minimum) heat-treat and surface-treat cost dicts keyed by treatment name."""
    ht_costs: Dict[str, float] = {}
    sf_costs: Dict[str, float] = {}

    eff_wt = part.effective_weight_kg
    batch_mass = eff_wt * total_qty

    ht_text = part.heat_treatment
    # Only auto-add stress relief to heavy weldments when JSON did NOT explicitly specify heat_treatment
    if (
        part.is_weldment_parent
        and not part.explicit_heat_treat_in_json
        and eff_wt >= 20.0
        and "去应力退火" not in ht_text
        and not ht_text
    ):
        ht_text = "去应力退火"
        part.heat_treatment = ht_text

    if ht_text and batch_mass > 0:
        for tr in rates.match_treatments(ht_text, "heat_treat"):
            ht_costs[tr.code] = round(batch_mass * tr.price_per_kg, 2)

    if part.surface_finish and batch_mass > 0:
        for tr in rates.match_treatments(part.surface_finish, "surface_treat"):
            sf_costs[tr.code] = round(batch_mass * tr.price_per_kg, 2)

    return ht_costs, sf_costs


def _apply_batch_minimums(
    per_part_maps: List[Dict[str, float]],
    batch_min: float | Dict[str, float],
    default_batch_min: float = 0.0,
) -> List[float]:
    """Ensure every active treatment category meets its vendor batch minimum, allocating pro-rata."""
    if isinstance(batch_min, (int, float)) and batch_min <= 0.0:
        return [round(sum(m.values()), 2) for m in per_part_maps]

    totals_by_key: Dict[str, float] = {}
    counts_by_key: Dict[str, int] = {}
    for m in per_part_maps:
        for k, v in m.items():
            totals_by_key[k] = totals_by_key.get(k, 0.0) + v
            counts_by_key[k] = counts_by_key.get(k, 0) + 1

    min_by_key: Dict[str, float] = {}
    scale_by_key: Dict[str, float] = {}
    for k, tot in totals_by_key.items():
        k_min = (
            float(batch_min.get(k, default_batch_min))
            if isinstance(batch_min, dict)
            else float(batch_min)
        )
        min_by_key[k] = max(0.0, k_min)
        if min_by_key[k] > 0.0 and tot < min_by_key[k]:
            scale_by_key[k] = (min_by_key[k] / tot) if tot > 0 else 1.0
        else:
            scale_by_key[k] = 1.0

    adjusted: List[float] = []
    for m in per_part_maps:
        part_sum = 0.0
        for k, v in m.items():
            if totals_by_key[k] == 0.0 and counts_by_key[k] > 0 and min_by_key[k] > 0.0:
                part_sum += min_by_key[k] / counts_by_key[k]
            else:
                part_sum += v * scale_by_key[k]
        adjusted.append(round(part_sum, 2))
    return adjusted


def _sync_subcontract_steps_with_cost(
    part: PartItem,
    step_type: str,
    target_cost: float,
    explicit_override: bool,
) -> float:
    """Reconcile subcontract step cost_rmb(s) with target_cost so sum(steps) is exact with zero drift."""
    target_cost = round(max(0.0, target_cost), 2)
    matching = [s for s in part.process_steps if s.step_type == step_type]

    if not matching:
        if target_cost <= 0.0:
            return 0.0
        # Auto-insert ordered subcontract step when user enters non-zero treatment cost override
        if step_type == "subcontract_ht":
            new_step = ProcessStep(
                step_no=1,
                name=f"外协热处理（{part.heat_treatment or '人工指定'}）",
                workcenter="外协热处理",
                equipment="外协热处理炉",
                description="人工复审指定外协热处理工序。",
                step_type="subcontract_ht",
                fixed_cost_rmb=target_cost if explicit_override else None,
                cost_rmb=target_cost,
            )
            # Insert before grinding or surface treatment if present
            insert_idx = len(part.process_steps)
            for idx, st in enumerate(part.process_steps):
                if st.workcenter == "精密磨削" or st.step_type == "subcontract_sf":
                    insert_idx = idx
                    break
            part.process_steps.insert(insert_idx, new_step)
        else:
            new_step = ProcessStep(
                step_no=1,
                name=f"外协表面处理（{part.surface_finish or '人工指定'}）",
                workcenter="外协表面处理",
                equipment="外协发蓝槽 / 喷涂线",
                description="人工复审指定外协表面处理工序。",
                step_type="subcontract_sf",
                fixed_cost_rmb=target_cost if explicit_override else None,
                cost_rmb=target_cost,
            )
            part.process_steps.append(new_step)
        for idx, st in enumerate(part.process_steps, start=1):
            st.step_no = idx * 10
        return target_cost

    # If step(s) exist and there's no part-level override, check if step(s) carry explicit fixed_cost_rmb
    if not explicit_override and any(s.fixed_cost_rmb is not None for s in matching):
        total_fixed = 0.0
        for st in matching:
            val = round(st.fixed_cost_rmb if st.fixed_cost_rmb is not None else 0.0, 2)
            st.cost_rmb = val
            total_fixed += val
        return round(total_fixed, 2)

    if len(matching) == 1:
        matching[0].cost_rmb = target_cost
        if explicit_override:
            matching[0].fixed_cost_rmb = target_cost
        return target_cost

    # Multiple subcontract steps of the same type: distribute pro-rata, putting 0.01 remainder on last
    weights = [max(0.0, s.fixed_cost_rmb or s.cost_rmb or 1.0) for s in matching]
    w_sum = sum(weights) or float(len(matching))
    allocated = 0.0
    for idx, st in enumerate(matching):
        if idx == len(matching) - 1:
            share = round(max(0.0, target_cost - allocated), 2)
        else:
            share = round(target_cost * (weights[idx] / w_sum), 2)
            allocated = round(allocated + share, 2)
        st.cost_rmb = share
        if explicit_override:
            st.fixed_cost_rmb = share
    return round(sum(s.cost_rmb for s in matching), 2)


def analyze_project(
    parts: List[PartItem],
    purchased_items: List[PurchasedItem],
    rates: ShopRatesConfig,
    audit_findings: Optional[List[AuditFinding]] = None,
    project_name: str = "板式送料机 Z25-20",
    bom_path: str = "",
    specs_dir: str = "",
    review_overrides: Optional[Dict[str, PartReviewOverride]] = None,
    excluded_drawing_nos: Optional[Collection[str]] = None,
    scheme_id: str = "default",
    scheme_name: str = "默认全套方案",
) -> ProjectAnalysisResult:
    """Run complete process planning, costing, review reconciliation, scheduling, and quotation analysis."""
    rates.sync_catalogs()
    batch_sets = rates.batch_sets
    analyzed_parts: List[PartItem] = [p.model_copy(deep=True) for p in parts]
    analyzed_purchased: List[PurchasedItem] = [item.model_copy(deep=True) for item in purchased_items]
    overrides_map = review_overrides or {}
    excluded_set: set[str] = {
        str(d or "").strip()
        for d in (excluded_drawing_nos or ())
        if str(d or "").strip()
    }
    clean_scheme_id = str(scheme_id or "").strip() or "default"
    clean_scheme_name = str(scheme_name or "").strip() or "默认全套方案"

    raw_ht_maps: List[Dict[str, float]] = []
    raw_sf_maps: List[Dict[str, float]] = []
    resolved_overrides: List[Optional[PartReviewOverride]] = []

    for part in analyzed_parts:
        part.included_in_cost = part.drawing_no.strip() not in excluded_set
        total_qty = part.qty * batch_sets
        ov = overrides_map.get(part.drawing_no)
        resolved_overrides.append(ov)

        # Apply review status, notes, extra cost, and custom steps
        if ov is not None:
            part.review_status = ov.review_status
            part.reviewer_note = ov.reviewer_note
            part.extra_cost_rmb = round(ov.extra_cost_rmb, 2)
            if ov.custom_steps is not None:
                part.custom_override_steps = [s.model_copy(deep=True) for s in ov.custom_steps]
        else:
            part.extra_cost_rmb = round(part.extra_cost_rmb, 2)

        # Blank spec & weight (respecting human override)
        blank_spec, blank_wt = compute_blank_spec_and_weight(part, rates)
        if ov is not None and ov.blank_weight_override_kg is not None:
            blank_wt = round(ov.blank_weight_override_kg, 4)
            part.blank_weight_overridden = True
            blank_spec = f"{blank_spec}（人工调参 {blank_wt:.3f}kg）"
        else:
            part.blank_weight_overridden = False
        part.blank_spec = blank_spec
        part.blank_weight_kg = blank_wt

        # Material unit price (respecting human override)
        if part.is_weldment_parent:
            default_mat_rate = rates.effective_welding_consumable_price()
        else:
            default_mat_rate = rates.resolve_material_price(part.material, part.category, part.part_type)
        if ov is not None and ov.material_price_override is not None:
            mat_rate = round(ov.material_price_override, 3)
            part.material_price_overridden = True
        else:
            mat_rate = round(default_mat_rate, 3)
            part.material_price_overridden = False
        part.material_unit_price = mat_rate
        part.material_cost = round(blank_wt * total_qty * mat_rate, 2)

        # Apply configured base material default treatments when drawing did not specify or waive them
        if not part.is_weldment_parent:
            mat_preset = rates.resolve_material_preset(part.material, part.category, part.part_type)
            notes_blob = " ".join(part.tech_notes)
            if (
                not part.heat_treatment
                and not part.explicit_heat_treat_in_json
                and mat_preset.default_heat_treatment
                and not any(tok in notes_blob for tok in ("不热处理", "免热处理"))
            ):
                part.heat_treatment = mat_preset.default_heat_treatment
            if (
                not part.surface_finish
                and not part.explicit_surface_treat_in_json
                and mat_preset.default_surface_finish
                and not any(tok in notes_blob for tok in ("不发蓝", "不喷漆", "本色", "免表面处理"))
            ):
                part.surface_finish = mat_preset.default_surface_finish

        # Compute raw treatments BEFORE route generation so heavy weldment auto-anneal is reflected in route
        ht_map, sf_map = _compute_raw_treatment_costs(part, total_qty, rates)

        # Generate / score process route (includes ordered subcontract_ht & subcontract_sf steps)
        steps = generate_process_route(part, rates)
        part.process_steps = steps

        # Exclude manually overridden HT/SF parts (and custom_steps that intentionally omit subcontract steps)
        # from automatic batch-min pooling so deleted subcontract steps are NEVER resurrected.
        custom_steps_active = ov is not None and ov.custom_steps is not None
        custom_has_ht = any(s.step_type == "subcontract_ht" for s in steps)
        custom_has_sf = any(s.step_type == "subcontract_sf" for s in steps)
        has_ht_ov = (
            (ov is not None and ov.heat_treat_cost_override is not None)
            or any(s.step_type == "subcontract_ht" and s.fixed_cost_rmb is not None for s in steps)
            or (custom_steps_active and not custom_has_ht)
        )
        has_sf_ov = (
            (ov is not None and ov.surface_treat_cost_override is not None)
            or any(s.step_type == "subcontract_sf" and s.fixed_cost_rmb is not None for s in steps)
            or (custom_steps_active and not custom_has_sf)
        )
        raw_ht_maps.append({} if has_ht_ov else ht_map)
        raw_sf_maps.append({} if has_sf_ov else sf_map)

    ht_min_map = {t.code: t.batch_min_rmb for t in rates.treatment_catalog if t.kind == "heat_treat"}
    sf_min_map = {t.code: t.batch_min_rmb for t in rates.treatment_catalog if t.kind == "surface_treat"}

    # Isolate batch-minimum pooling: excluded parts never affect included parts' minimum allocation.
    inc_indices = [i for i, p in enumerate(analyzed_parts) if p.included_in_cost]
    ht_auto_totals: List[float] = [0.0] * len(analyzed_parts)
    sf_auto_totals: List[float] = [0.0] * len(analyzed_parts)
    if inc_indices:
        inc_ht = _apply_batch_minimums(
            [raw_ht_maps[i] for i in inc_indices],
            ht_min_map,
            default_batch_min=rates.heat_treat_batch_min_rmb,
        )
        inc_sf = _apply_batch_minimums(
            [raw_sf_maps[i] for i in inc_indices],
            sf_min_map,
            default_batch_min=rates.surface_treat_batch_min_rmb,
        )
        for pos, idx in enumerate(inc_indices):
            ht_auto_totals[idx] = inc_ht[pos]
            sf_auto_totals[idx] = inc_sf[pos]
    for idx, part in enumerate(analyzed_parts):
        if not part.included_in_cost:
            ht_auto_totals[idx] = _apply_batch_minimums(
                [raw_ht_maps[idx]],
                ht_min_map,
                default_batch_min=rates.heat_treat_batch_min_rmb,
            )[0]
            sf_auto_totals[idx] = _apply_batch_minimums(
                [raw_sf_maps[idx]],
                sf_min_map,
                default_batch_min=rates.surface_treat_batch_min_rmb,
            )[0]

    for part, ov, ht_auto, sf_auto in zip(analyzed_parts, resolved_overrides, ht_auto_totals, sf_auto_totals):
        total_qty = part.qty * batch_sets

        # Reconcile subcontract_ht step(s)
        if ov is not None and ov.heat_treat_cost_override is not None:
            part.heat_treat_overridden = True
            final_ht = _sync_subcontract_steps_with_cost(
                part, "subcontract_ht", ov.heat_treat_cost_override, explicit_override=True
            )
        else:
            has_step_fixed_ht = any(
                s.step_type == "subcontract_ht" and s.fixed_cost_rmb is not None
                for s in part.process_steps
            )
            part.heat_treat_overridden = has_step_fixed_ht
            final_ht = _sync_subcontract_steps_with_cost(
                part, "subcontract_ht", ht_auto, explicit_override=False
            )

        # Reconcile subcontract_sf step(s)
        if ov is not None and ov.surface_treat_cost_override is not None:
            part.surface_treat_overridden = True
            final_sf = _sync_subcontract_steps_with_cost(
                part, "subcontract_sf", ov.surface_treat_cost_override, explicit_override=True
            )
        else:
            has_step_fixed_sf = any(
                s.step_type == "subcontract_sf" and s.fixed_cost_rmb is not None
                for s in part.process_steps
            )
            part.surface_treat_overridden = has_step_fixed_sf
            final_sf = _sync_subcontract_steps_with_cost(
                part, "subcontract_sf", sf_auto, explicit_override=False
            )

        # Exact single-source-of-truth cost aggregation from process_steps (zero 0.01 rounding drift!)
        part.welding_cost = round(
            sum(s.cost_rmb for s in part.process_steps if s.step_type == "inhouse" and s.workcenter == "铆焊"),
            2,
        )
        part.machining_cost = round(
            sum(s.cost_rmb for s in part.process_steps if s.step_type == "inhouse" and s.workcenter != "铆焊"),
            2,
        )
        part.heat_treat_cost = round(final_ht, 2)
        part.surface_treat_cost = round(final_sf, 2)

        part.batch_cost = round(
            part.material_cost
            + part.machining_cost
            + part.welding_cost
            + part.heat_treat_cost
            + part.surface_treat_cost
            + part.extra_cost_rmb,
            2,
        )
        part.unit_cost = round(part.batch_cost / total_qty, 2) if total_qty > 0 else 0.0
        orig_scaled = (part.orig_total_cost or 0.0) * batch_sets
        part.orig_diff = round(part.batch_cost - orig_scaled, 2)

    # Purchased cost
    for item in analyzed_purchased:
        item.recompute_total()
    purchased_per_set = round(sum(item.total_price_rmb for item in analyzed_purchased), 2)
    purchased_cost = round(purchased_per_set * batch_sets, 2)

    # Costed parts strictly drive project totals, schedule, and quotation
    costed_parts = [p for p in analyzed_parts if p.included_in_cost]

    # Final assembly hours & cost (zero when no costed parts and no purchased items exist)
    if not analyzed_parts and not analyzed_purchased:
        final_asm_hours = 0.0
        final_asm_cost = 0.0
        wc_loads = []
        stages = []
        bottleneck = "暂无待加工零件"
        work_days = 0.0
        cal_days = 0
        total_hours = 0.0
    elif not costed_parts and not analyzed_purchased:
        final_asm_hours = 0.0
        final_asm_cost = 0.0
        wc_loads = []
        stages = []
        bottleneck = "当前方案无计入零件"
        work_days = 0.0
        cal_days = 0
        total_hours = 0.0
    else:
        final_asm_hours = round(rates.final_assembly_hours_per_set * batch_sets, 2)
        final_asm_cost = round(final_asm_hours * rates.effective_assembly_rate(), 2)

        # Build 8-workcenter load & 5-stage Gantt schedule strictly from costed_parts + purchased
        wc_loads, stages, bottleneck, work_days, cal_days = build_production_schedule(
            costed_parts, analyzed_purchased, rates
        )
        total_hours = round(sum(w.total_hours for w in wc_loads), 2)

    # Totals (avoiding weldment parent weight double-counting in machine net/blank weight)
    leaf_parts = [p for p in costed_parts if not p.is_weldment_parent]
    total_net_weight = round(sum(p.effective_weight_kg * p.qty for p in leaf_parts), 2)
    total_blank_weight = round(sum(p.blank_weight_kg * p.qty for p in leaf_parts), 2)

    total_mat_cost = round(sum(p.material_cost for p in costed_parts), 2)
    total_mach_cost = round(sum(p.machining_cost for p in costed_parts), 2)
    total_weld_cost = round(sum(p.welding_cost for p in costed_parts), 2)
    total_ht_cost = round(sum(p.heat_treat_cost for p in costed_parts), 2)
    total_sf_cost = round(sum(p.surface_treat_cost for p in costed_parts), 2)
    total_extra_cost = round(sum(p.extra_cost_rmb for p in costed_parts), 2)
    self_made_cost = round(sum(p.batch_cost for p in costed_parts), 2)

    reviewed_cnt = sum(1 for p in analyzed_parts if p.review_status == "已复审")
    adjusted_cnt = sum(1 for p in analyzed_parts if p.review_status == "已调整")
    flagged_cnt = sum(1 for p in analyzed_parts if p.review_status == "存疑待核")

    orig_reported = round(sum((p.orig_total_cost or 0.0) for p in costed_parts) * batch_sets, 2)

    # Commercial quote waterfall
    direct_subtotal = round(self_made_cost + final_asm_cost + purchased_cost, 2)
    overhead_cost = round(direct_subtotal * (rates.overhead_pct / 100.0), 2)
    profit_cost = round((direct_subtotal + overhead_cost) * (rates.profit_pct / 100.0), 2)
    subtotal_excl_vat = round(direct_subtotal + overhead_cost + profit_cost, 2)
    vat_cost = round(subtotal_excl_vat * (rates.vat_pct / 100.0), 2) if rates.include_vat else 0.0
    grand_total = round(subtotal_excl_vat + vat_cost, 2)
    unit_machine_quote = round(grand_total / batch_sets, 2)

    findings = list(audit_findings) if audit_findings is not None else []
    audit_impact = round(sum(f.financial_impact_rmb for f in findings), 2)

    return ProjectAnalysisResult(
        project_name=project_name,
        bom_path=bom_path,
        specs_dir=specs_dir,
        rates=rates.model_copy(deep=True),
        parts=analyzed_parts,
        purchased_items=analyzed_purchased,
        audit_findings=findings,
        workcenter_loads=wc_loads,
        schedule_stages=stages,
        active_scheme_id=clean_scheme_id,
        active_scheme_name=clean_scheme_name,
        total_part_types=len(analyzed_parts),
        included_part_types=len(costed_parts),
        excluded_part_types=len(analyzed_parts) - len(costed_parts),
        total_piece_count=sum(p.qty for p in costed_parts) * batch_sets,
        specs_verified_count=sum(1 for p in analyzed_parts if p.has_json_spec),
        reviewed_part_count=reviewed_cnt,
        adjusted_part_count=adjusted_cnt,
        flagged_part_count=flagged_cnt,
        total_net_weight_kg=total_net_weight,
        total_blank_weight_kg=total_blank_weight,
        total_hours=total_hours,
        total_material_cost=total_mat_cost,
        total_machining_cost=total_mach_cost,
        total_welding_cost=total_weld_cost,
        total_heat_treat_cost=total_ht_cost,
        total_surface_treat_cost=total_sf_cost,
        total_extra_cost=total_extra_cost,
        self_made_cost=self_made_cost,
        final_assembly_hours=final_asm_hours,
        final_assembly_cost=final_asm_cost,
        purchased_cost=purchased_cost,
        direct_cost_subtotal=direct_subtotal,
        overhead_cost=overhead_cost,
        profit_cost=profit_cost,
        subtotal_excl_vat=subtotal_excl_vat,
        vat_cost=vat_cost,
        grand_total_quote=grand_total,
        unit_machine_quote=unit_machine_quote,
        orig_bom_reported_total=orig_reported,
        orig_bom_diff=round(self_made_cost - orig_reported, 2),
        audit_total_financial_impact=audit_impact,
        bottleneck_workcenter=bottleneck,
        total_working_days=work_days,
        total_calendar_days=cal_days,
    )
