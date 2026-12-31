"""Workshop load aggregation, bottleneck detection, and 5-stage critical path scheduling."""

from __future__ import annotations

import math
from typing import Dict, List, Tuple

from mfg_quote import WORKCENTER_ORDER
from mfg_quote.models import (
    PartItem,
    PurchasedItem,
    ScheduleStage,
    ShopRatesConfig,
    WorkcenterLoad,
)


def build_production_schedule(
    parts: List[PartItem],
    purchased_items: List[PurchasedItem],
    rates: ShopRatesConfig,
) -> Tuple[List[WorkcenterLoad], List[ScheduleStage], str, float, int]:
    """Aggregate 8 in-house workcenter loads, detect bottleneck, and build 5-stage critical path Gantt."""
    hours_by_wc: Dict[str, float] = {wc: 0.0 for wc in WORKCENTER_ORDER}
    cost_by_wc: Dict[str, float] = {wc: 0.0 for wc in WORKCENTER_ORDER}

    # Separate leaf-part machining (including heavy-plate gantry) vs weldment post-machining hours
    part_mach_wc_hours: Dict[str, float] = {
        wc: 0.0 for wc in ("车削", "铣削/CNC", "大型龙门镗铣", "钻攻插槽", "精密磨削")
    }
    weldment_gantry_hours: float = 0.0
    weldment_other_post_mach_hours: float = 0.0

    has_heat_treat = False
    has_surface_treat = False
    has_stress_relief = False
    has_weldments = False

    for part in parts:
        if part.is_weldment_parent:
            has_weldments = True
        if part.heat_treatment:
            if "去应力退火" in part.heat_treatment:
                has_stress_relief = True
            if any(k in part.heat_treatment for k in ("T235", "T265", "42HRC", "48HRC")):
                has_heat_treat = True
        if part.surface_finish and "发蓝" in part.surface_finish:
            has_surface_treat = True

        for step in part.process_steps:
            # Subcontract steps (外协热处理 / 外协表面处理) are tracked via external lead times, NOT shop machine hours
            if step.step_type != "inhouse" or step.workcenter not in hours_by_wc:
                if step.step_type == "subcontract_ht" and step.cost_rmb > 0:
                    if "去应力" in step.name or "退火" in step.name:
                        has_stress_relief = True
                    else:
                        has_heat_treat = True
                elif step.step_type == "subcontract_sf" and step.cost_rmb > 0 and "发蓝" in step.name:
                    has_surface_treat = True
                continue

            wc_name = step.workcenter
            hours_by_wc[wc_name] += step.total_hours
            cost_by_wc[wc_name] += step.cost_rmb

            if part.is_weldment_parent:
                if wc_name == "大型龙门镗铣":
                    weldment_gantry_hours += step.total_hours
                elif wc_name != "铆焊":
                    weldment_other_post_mach_hours += step.total_hours
            elif wc_name in part_mach_wc_hours:
                part_mach_wc_hours[wc_name] += step.total_hours

    # Add machine-level final assembly, trial run, and painting hours to 装配调试
    final_asm_hours = rates.final_assembly_hours_per_set * rates.batch_sets
    hours_by_wc["装配调试"] += final_asm_hours
    cost_by_wc["装配调试"] += final_asm_hours * rates.effective_assembly_rate()

    loads: List[WorkcenterLoad] = []
    for wc_name in WORKCENTER_ORDER:
        cfg = rates.get_workcenter(wc_name)
        eff_cap = cfg.effective_daily_capacity_hours
        tot_h = round(hours_by_wc[wc_name], 2)
        load_days = round(tot_h / eff_cap, 2) if eff_cap > 0 else 0.0
        loads.append(
            WorkcenterLoad(
                workcenter=wc_name,
                total_hours=tot_h,
                machine_count=cfg.machine_count,
                daily_hours=cfg.daily_hours,
                efficiency=cfg.efficiency,
                effective_daily_capacity_h=round(eff_cap, 2),
                load_days=load_days,
                utilization_pct=0.0,
                is_bottleneck=False,
                total_cost_rmb=round(cost_by_wc[wc_name], 2),
            )
        )

    max_load_days = max((w.load_days for w in loads), default=0.0)
    bottleneck_name = WORKCENTER_ORDER[0]
    if max_load_days > 0:
        bottleneck_set = False
        for w in loads:
            w.utilization_pct = round(w.load_days / max_load_days * 100.0, 1)
            if not bottleneck_set and w.load_days == max_load_days:
                w.is_bottleneck = True
                bottleneck_name = w.workcenter
                bottleneck_set = True

    load_map = {w.workcenter: w for w in loads}
    purchased_max_lead = max((item.lead_days for item in purchased_items), default=0.0)

    # --- 5-Stage Critical Path Gantt Schedule ---
    cut_days = load_map["下料切割"].load_days
    s1_start = 0.0
    s1_dur = round(max(2.0, rates.material_procurement_lead_days + cut_days * 0.55), 1)
    s1_end = round(s1_start + s1_dur, 1)

    mach_stage_days = 0.0
    for wc_name, hrs in part_mach_wc_hours.items():
        cap = load_map[wc_name].effective_daily_capacity_h
        if cap > 0:
            mach_stage_days = max(mach_stage_days, hrs / cap)
    s2_start = round(max(1.0, rates.material_procurement_lead_days * 0.7), 1)
    s2_dur = round(max(2.0, mach_stage_days * 1.15 + 1.0) if mach_stage_days > 0 else 1.0, 1)
    s2_end = round(s2_start + s2_dur, 1)

    ht_days = rates.external_heat_treat_lead_days if has_heat_treat else 0.0
    sf_days = rates.external_surface_treat_lead_days if has_surface_treat else 0.0
    grind_days = load_map["精密磨削"].load_days
    s3_start = round(s2_start + s2_dur * 0.55, 1)
    if has_heat_treat or has_surface_treat:
        s3_dur = round(
            max(2.0, ht_days + sf_days * 0.6 + min(grind_days * 0.5, 3.0)),
            1,
        )
    else:
        s3_dur = 1.0
    s3_end = round(s3_start + s3_dur, 1)

    weld_days = load_map["铆焊"].load_days
    gantry_cap = max(1.0, load_map["大型龙门镗铣"].effective_daily_capacity_h)
    cnc_cap = max(1.0, load_map["铣削/CNC"].effective_daily_capacity_h)
    weldment_gantry_days = round(weldment_gantry_hours / gantry_cap, 2)
    weldment_other_post_days = round(weldment_other_post_mach_hours / cnc_cap, 2)
    stress_days = 2.0 if (has_weldments and has_stress_relief) else 0.0
    s4_start = round(s1_end + 1.0, 1)
    if has_weldments or weld_days > 0 or weldment_gantry_hours > 0 or weldment_other_post_mach_hours > 0:
        s4_dur = round(
            max(3.0, weld_days + stress_days + weldment_gantry_days + weldment_other_post_days * 0.5),
            1,
        )
    else:
        s4_dur = 0.0
    s4_end = round(s4_start + s4_dur, 1)

    asm_days = load_map["装配调试"].load_days
    s5_start = round(max(s2_end, s3_end, s4_end, purchased_max_lead), 1)
    s5_dur = round(max(2.0, asm_days), 1)
    s5_end = round(s5_start + s5_dur, 1)

    pre_asm_max = max(s2_end, s3_end, s4_end)
    stages = [
        ScheduleStage(
            stage_no=1,
            name="阶段1：原材料采购与下料切割",
            start_day=s1_start,
            duration_days=s1_dur,
            end_day=s1_end,
            workcenters=["下料切割"],
            description=f"板材/棒材/铸坯及外购件采购下单，同步开展数控切割与锯床下料（下料负荷 {cut_days:.1f} 天）。",
            is_critical=True,
        ),
        ScheduleStage(
            stage_no=2,
            name="阶段2：零件机加工与子件制备",
            start_day=s2_start,
            duration_days=s2_dur,
            end_day=s2_end,
            workcenters=["车削", "铣削/CNC", "大型龙门镗铣", "钻攻插槽", "精密磨削"],
            description="带轮、轴套、导轨板、重型侧板、齿轮星轮、剖分轴承座及焊件子件批量机加工。",
            is_critical=(abs(s2_end - pre_asm_max) <= 0.5 or abs(s3_end - pre_asm_max) <= 0.5),
        ),
        ScheduleStage(
            stage_no=3,
            name="阶段3：外协热处理与表面发蓝",
            start_day=s3_start,
            duration_days=s3_dur,
            end_day=s3_end,
            workcenters=["精密磨削"],
            description="45/40Cr 零件外协调质(T235/T265)、淬火(42/48HRC)、发蓝处理及热后精磨。",
            is_critical=(abs(s3_end - pre_asm_max) <= 0.5),
        ),
        ScheduleStage(
            stage_no=4,
            name="阶段4：焊接组对/时效与焊后精加工",
            start_day=s4_start,
            duration_days=s4_dur,
            end_day=s4_end,
            workcenters=["铆焊", "大型龙门镗铣"],
            description=(
                f"焊接组件组对焊接（{weld_days:.1f}天）、去应力时效（{stress_days:.1f}天）"
                f"及焊后龙门镗铣精加工（{weldment_gantry_days:.1f}天）与其余焊后精加（{weldment_other_post_days:.1f}天）。"
                if s4_dur > 0
                else "本项目无焊接结构件，无需焊接与焊后时效阶段。"
            ),
            is_critical=(s4_dur > 0 and abs(s4_end - pre_asm_max) <= 0.5),
        ),
        ScheduleStage(
            stage_no=5,
            name="阶段5：整机装配、试车与涂装验收",
            start_day=s5_start,
            duration_days=s5_dur,
            end_day=s5_end,
            workcenters=["装配调试"],
            description=f"机械总装、传动调试、电气接线、空载/负载试车及工业涂装验收（{asm_days:.1f}天）。",
            is_critical=True,
        ),
    ]

    total_working_days = round(s5_end, 1)
    total_calendar_days = int(math.ceil(total_working_days * 7.0 / 5.0))
    return loads, stages, bottleneck_name, total_working_days, total_calendar_days
