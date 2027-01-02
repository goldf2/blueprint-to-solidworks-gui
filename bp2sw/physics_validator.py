"""Physics-based theoretical mass and dimension sanity validation."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Sequence, Tuple

from .schemas import BlueprintSpec, QAIssue, QAReport, TaskRecord


QA_CAD_SIMPLIFICATION_RULE: str = (
    "工程标准简化口径：齿轮（直齿/斜齿/锥齿/蜗轮）按齿顶圆/分度圆光坯加准确轮毂、腹板、内孔、键槽与质量建模属 SolidWorks 常规标准做法，"
    "不得仅因未切真实渐开线螺旋齿廓而判定 3D 不合格或扣超 5 分（记为 info 即可）；"
    "外螺纹/内螺孔按标准光杆/底孔加退刀槽与倒角建模、未切物理螺旋牙亦属标准做法，不得据此判 3D 不合格。"
)


_PARAMETRIC_CATEGORY_ATTR: Dict[str, str] = {
    "plate_with_holes": "plate",
    "shaft_or_bolt": "shaft_or_bolt",
    "v_pulley": "v_pulley",
    "bushing_or_flange": "bushing_or_flange",
    "profile_tube": "profile_tube",
}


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
    if spec.category == "non_part_drawing":
        return ValidationResult(estimated_mass_kg=None, mass_diff_pct=None, warnings=[], ok=True)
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
        step_spans = []
        cur_x = 0.0
        for st in s.steps:
            r_out = st.diameter_mm / 2.0
            r_in = s.bore_diameter_mm / 2.0
            v += math.pi * max(r_out**2 - r_in**2, 0.0) * st.length_mm
            step_spans.append((cur_x, cur_x + st.length_mm, st.diameter_mm))
            cur_x += st.length_mm

        for wf in s.wrench_flats:
            if wf.x_end_mm <= wf.x_start_mm or wf.across_flats_mm <= 0:
                continue
            h_af = wf.across_flats_mm / 2.0
            for sx0, sx1, sdia in step_spans:
                ov0 = max(sx0, wf.x_start_mm)
                ov1 = min(sx1, wf.x_end_mm)
                ov_len = ov1 - ov0
                r_step = sdia / 2.0
                if ov_len > 0 and h_af < r_step:
                    seg_area = (r_step ** 2) * math.acos(h_af / r_step) - h_af * math.sqrt(max(r_step ** 2 - h_af ** 2, 0.0))
                    v -= 2.0 * seg_area * ov_len

        for eh in s.end_bolt_holes:
            if eh.count > 0 and eh.diameter_mm > 0 and eh.depth_mm > 0:
                v -= eh.count * math.pi * (eh.diameter_mm / 2.0) ** 2 * eh.depth_mm

        for rh in s.radial_holes:
            if rh.diameter_mm <= 0:
                continue
            d_local = 0.0
            for sx0, sx1, sdia in step_spans:
                if sx0 - 1e-6 <= rh.x_mm <= sx1 + 1e-6:
                    d_local = sdia
                    break
            if d_local <= 0.0 and step_spans:
                d_local = step_spans[0][2]
            eff_wall = max(d_local - max(s.bore_diameter_mm, 0.0), 0.0)
            if rh.through_all or not rh.depth_mm:
                eff_len = eff_wall
            else:
                eff_len = min(max(rh.depth_mm, 0.0), eff_wall)
            v -= math.pi * (rh.diameter_mm / 2.0) ** 2 * eff_len

        vol_mm3 = max(v, 0.0)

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


def _has_populated_subspec(spec: BlueprintSpec) -> bool:
    """Return True if spec is non-parametric or its matching parametric sub-model is populated."""
    sub_attr = _PARAMETRIC_CATEGORY_ATTR.get(spec.category)
    if sub_attr is None:
        return True
    return getattr(spec, sub_attr, None) is not None


def needs_spec_self_check_retry(
    spec: BlueprintSpec,
    val: ValidationResult,
) -> Tuple[bool, List[str]]:
    """Determine whether Stage-1 blueprint reading should trigger a physics self-check re-read."""
    reasons: List[str] = []
    if val.warnings:
        reasons.extend(val.warnings)
    if spec.confidence < 0.72:
        reasons.append(
            f"识图置信度偏低 ({spec.confidence:.2f} < 0.72)，请放大零件主体视图逐项核对关键尺寸与公差。"
        )
    sub_attr = _PARAMETRIC_CATEGORY_ATTR.get(spec.category)
    if sub_attr is not None and getattr(spec, sub_attr, None) is None:
        reasons.append(
            f"类别为 {spec.category}，但对应参数化子结构 `{sub_attr}` 缺失（为 None），"
            "请补全完整几何参数或改用 custom_script。"
        )
    return (len(reasons) > 0, reasons)


def is_better_or_equal_spec_candidate(
    cand_spec: BlueprintSpec,
    cand_val: ValidationResult,
    prev_spec: BlueprintSpec,
    prev_val: ValidationResult,
) -> bool:
    """Compare Stage-1 self-check candidate against previous spec.

    Never replaces a populated parametric spec with a missing-submodel spec;
    prefers populated sub-spec, fewer physics warnings, and higher confidence.
    """
    cand_pop = _has_populated_subspec(cand_spec)
    prev_pop = _has_populated_subspec(prev_spec)
    if prev_pop and not cand_pop:
        return False
    if cand_pop and not prev_pop:
        return True
    cand_key = (-len(cand_val.warnings), float(cand_spec.confidence))
    prev_key = (-len(prev_val.warnings), float(prev_spec.confidence))
    return cand_key >= prev_key


_PURE_2D_DRAWING_CTX_RE = re.compile(
    r"2D|二维|工程图|剖视图|剖面图|主视图|左视图|右视图|俯视图|端视图|投影视图"
    r"|标题栏|技术要求|中心线|中心符号|分度圆|剖切|虚线|drawing|title\s*block|centerline",
    re.IGNORECASE,
)

_PURE_2D_ANNOTATION_OMISSION_RE = re.compile(
    r"(?:未标[注出]?|漏标[注]?|缺标[注]?|少标[注]?|未注[明出]?|未绘制(?:中心线|分度圆|虚线|剖面线|符号)"
    r"|遗漏[^，。；;\n]{0,20}(?:标注|尺寸|公差|粗糙度|注释|说明|中心线|中心符号|分度圆|符号|文字|技术要求|标题栏|剖面线|剖视|虚线|PCD)"
    r"|缺[少失][^，。；;\n]{0,20}(?:标注|尺寸标注|公差标注|粗糙度标注|注释|说明|中心线|中心符号|分度圆|符号|技术要求|标题栏|剖面线|剖切|虚线|PCD|比例|图号|文字)"
    r"|(?:missing|omitted|lacks?)\s+[^.,;\n]{0,24}(?:dimension|annotation|callout|centerline|section\s+label|title\s*block|tech\s*note|tolerance|pcd|hidden\s+line))",
    re.IGNORECASE,
)

_THREE_D_OR_VALUE_DEFECT_RE = re.compile(
    r"(?:(?:3D|三维|实体|模型|建模|造型|立体|几何|轮廓|外形)[^，。；;\n,!！?？]{0,14}"
    r"(?:错|误|缺|漏|少|多|偏|不符|不一致|异常|问题|变形|失真|未建|未打出|未切除|未加工|未生成|未做出|未开|反了|不对|差异|需修|不匹配)"
    r"|(?:错|误|缺|漏|少|未建|修改|修正|重建|重新建模|切换)[^，。；;\n,!！?？]{0,10}"
    r"(?:3D|三维|实体|模型|建模|造型|几何|轮廓|特征|custom_script|BlueprintSpec|参数化|模板)"
    r"|漏孔|少孔|多孔|孔数|孔位|槽数|缺键槽|缺倒角|缺圆角|漏特征|加强筋|折弯|穿透"
    r"|未打出|未切除|未加工|未生成|未做出|未开|重新建模"
    r"|没有(?!(?:标[注出]?|尺寸|公差|粗糙度|中心线|分度圆|虚线|剖面线|标题栏|技术要求|注释|说明|符号|PCD))"
    r"|应为[^，。；;\n]{1,12}(?:而非|而不是)|改为"
    r"|壁厚错|厚度错|直径错|长度错|角度错|尺寸错|数值错|标错|误标|读错|算错"
    r"|偏差|不符|不一致|不对|错误|偏大|偏小|偏长|偏短|数量级|过长|过短|过大|过小|135°"
    r"|(?:缺[少失]|遗漏)[^，。；;\n]{0,12}(?:孔|键槽|带槽|凹槽|长圆槽|台阶|阶梯|扁方|凸台|法兰|轮毂|倒角|圆角|螺纹|特征)"
    r"(?!(?:的)?(?:标注|尺寸|公差|注释|说明|符号|文字|中心线|PCD))"
    r"|(?:增加|补充|添加|补齐)[^，。；;\n]{0,8}(?:孔|键槽|带槽|凹槽|长圆槽|台阶|阶梯|扁方|凸台|法兰|轮毂|倒角|圆角|螺纹|槽|特征)"
    r"(?!(?:的)?(?:标注|尺寸|公差|注释|说明|符号|文字|中心线|PCD))"
    r"|(?:wrong|incorrect|mismatch|has\s+no"
    r"|\bno\s+(?:\w+\s+){0,2}(?:hole|slot|keyway|groove|chamfer|fillet|step|boss|rib|feature)s?"
    r"|\b(?:add|create|cut|drill|model|fix)\s+(?:\d+\s+)?(?:[\w-]+\s+){0,2}(?:hole|slot|keyway|groove|chamfer|fillet|step|boss|rib|feature|flange|hub|thread|wall)s?(?!\s+(?:dimension|annotation|callout|label|note|tolerance))"
    r"|missing\s+(?:hole|keyway|groove|step|chamfer|fillet|feature|boss|slot|rib)"
    r"|3d\s+(?:model|geometry|solid|shape)\s+(?:error|wrong|defect|mismatch|missing)))",
    re.IGNORECASE,
)

_POSITIVE_NEGATION_RE = re.compile(
    r"无明显(?:偏差|错误|问题|差异|异常|缺陷)|无(?:偏差|错误|问题|异常|差异|缺陷)|没有(?:明显)?(?:偏差|错误|问题|异常|差异|缺陷)"
    r"|\bno\s+(?:obvious\s+|3d\s+)?(?:error|defect|mismatch|deviation|issue)s?\b",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(
    r"[，。；;\n]+|\s*(?:并且|而且|且|同时|但是|但)\s*|\s+\b(?:and|while|but)\b\s+",
    re.IGNORECASE,
)

_PURE_2D_DRAFTING_ONLY_FRAGMENT_RE = re.compile(
    r"^\s*(?:the\s+|a\s+|an\s+|some\s+|its\s+)?"
    r"(?:(?:2d|drawing|view|section|end\s+view|front\s+view|title\s*block|tech(?:nical)?\s*notes?|dimension|annotation|callout|centerline|center\s*mark|pcd|tolerance|roughness|hidden\s+line|hatch|symbol|label|text|note)s?"
    r"|(?:2D|二维|工程图|视图|剖视图|端视图|主视图|标题栏|技术要求|标注|尺寸标注|公差标注|粗糙度标注|中心线|中心符号|分度圆|剖面线|虚线|注释|说明|PCD|符号|文字))"
    r"(?:\s+(?:of|for|on|in)\s+[\wØ×./+-]+)?\s*$",
    re.IGNORECASE,
)


def _has_3d_or_value_defect_signal(text: str, *, strip_positive_negations: bool = False) -> bool:
    """Return True if text indicates a 3D geometry, missing physical feature, or wrong dimension value defect."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if strip_positive_negations:
        cleaned = _POSITIVE_NEGATION_RE.sub("", cleaned)
    return bool(_THREE_D_OR_VALUE_DEFECT_RE.search(cleaned))


def _is_pure_2d_drawing_annotation_omission(issue: QAIssue) -> bool:
    """Return True iff every clause of issue explicitly describes only a 2D drawing annotation/drafting
    omission with zero 3D/geometry/physical-feature/dimension-value defect signals (fail-closed)."""
    desc = (issue.description or "").strip()
    fix = (issue.suggested_fix or "").strip()
    combined = f"{desc} {fix}".strip()
    if not desc:
        return False
    if _has_3d_or_value_defect_signal(combined):
        return False
    if not _PURE_2D_DRAWING_CTX_RE.search(combined):
        return False
    if not _PURE_2D_ANNOTATION_OMISSION_RE.search(desc):
        return False
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(desc) if c and c.strip()]
    if not clauses:
        return False
    return all(
        bool(_PURE_2D_ANNOTATION_OMISSION_RE.search(cl))
        or bool(_PURE_2D_DRAFTING_ONLY_FRAGMENT_RE.match(cl))
        for cl in clauses
    )


def needs_qa_repair(
    report: QAReport,
    pass_threshold: int = 85,
) -> Tuple[bool, str]:
    """Determine whether Stage-3 visual QA should trigger an automatic closed-loop repair round."""
    has_critical = any(issue.severity == "critical" for issue in report.issues)
    if report.passed and report.score >= pass_threshold and not has_critical:
        return False, ""

    summary = (report.summary or "").strip()
    actionable = [i for i in report.issues if i.severity in ("critical", "warning")]
    if (
        actionable
        and all(_is_pure_2d_drawing_annotation_omission(i) for i in actionable)
        and not _has_3d_or_value_defect_signal(summary, strip_positive_negations=True)
    ):
        return False, ""

    lines: List[str] = [
        f"视觉质检未达标（评分：{report.score}/100，及格线：{pass_threshold}，结论：{'通过' if report.passed else '未通过'}）。"
    ]
    if summary:
        lines.append(f"质检摘要：{summary}")

    if actionable:
        lines.append("主要缺陷与修复建议：")
        for idx, issue in enumerate(actionable, start=1):
            sev_label = "严重" if issue.severity == "critical" else "警告"
            desc = (issue.description or "").strip()
            fix = (issue.suggested_fix or "").strip()
            fix_part = f"；建议修复：{fix}" if fix else ""
            lines.append(f"{idx}. [{sev_label}] {desc}{fix_part}")

    lines.append(
        "修复重点：请聚焦修正 3D 实体几何造型与 BlueprintSpec 参数（尺寸/孔位/特征/类别），无需尝试修改 2D 工程图自动标注逻辑。"
    )
    return True, "\n".join(lines)


def classify_qa_repair_action(
    report: QAReport,
    threshold: float = 85.0,
    *,
    mass_diff_pct: Optional[float] = None,
    failed_boss_count: int = 0,
    failed_cut_count: int = 0,
    unconsumed_sketch_count: int = 0,
) -> Literal["none", "reannotate_2d", "rebuild_3d"]:
    """Classify the minimal QA repair action for a QAReport.

    Returns:
      - "none": report passes threshold with no critical defects and no failed solid features.
      - "reannotate_2d": 3D geometry is sound (score >= threshold with no critical 3D defects,
        only 2D annotation/view defects with no critical 3D defects, or objective 3D metrics
        confirm an accurate solid while 2D score is below threshold) so only the 2D drawing
        needs regeneration.
      - "rebuild_3d": 3D geometry rebuild is required.
    """
    safe_failed_bosses = int(failed_boss_count or 0)
    if safe_failed_bosses > 0:
        return "rebuild_3d"

    has_critical = any(issue.severity == "critical" for issue in report.issues)
    if report.passed and report.score >= threshold and not has_critical:
        return "none"

    score_3d = report.geometry_3d_score
    score_2d = report.drawing_2d_score
    safe_failed_cuts = int(failed_cut_count or 0)
    safe_unconsumed = int(unconsumed_sketch_count or 0)
    objective_3d_strong = (
        mass_diff_pct is not None
        and math.isfinite(float(mass_diff_pct))
        and abs(float(mass_diff_pct)) <= 8.0
        and safe_failed_bosses == 0
        and safe_failed_cuts == 0
        and safe_unconsumed == 0
    )
    if (
        objective_3d_strong
        and (score_3d is None or score_3d >= 50)
        and (score_2d is not None and score_2d < threshold)
    ):
        return "reannotate_2d"

    has_3d_critical = False
    for issue in report.issues:
        if issue.severity != "critical":
            continue
        if issue.category == "geometry_3d":
            has_3d_critical = True
            break
        if issue.category in ("drawing_2d", "title_block"):
            continue
        if not _is_pure_2d_drawing_annotation_omission(issue):
            has_3d_critical = True
            break

    if has_3d_critical:
        return "rebuild_3d"

    if score_3d is not None:
        return "reannotate_2d" if score_3d >= threshold else "rebuild_3d"

    actionable = [i for i in report.issues if i.severity in ("critical", "warning")]
    only_2d_issues = bool(actionable) and all(
        i.category in ("drawing_2d", "title_block") or _is_pure_2d_drawing_annotation_omission(i)
        for i in actionable
    )
    summary_has_3d = _has_3d_or_value_defect_signal(
        report.summary or "", strip_positive_negations=True
    )
    if only_2d_issues and not summary_has_3d:
        return "reannotate_2d"

    return "rebuild_3d"


_QA_TRANSIENT_TOKENS = ("排队", "质检中", "等待AGY", "自愈纠错", "重出2D")
_QA_UNSCORED_STATUSES = frozenset({"", "未质检", "待复检", "已跳过", "质检失败"})


def _has_3d_critical_issue(issues: Sequence[QAIssue]) -> bool:
    """Return True if any critical issue concerns 3D geometry or non-pure-2D defects."""
    for iss in issues:
        if iss.severity != "critical":
            continue
        if iss.category == "geometry_3d":
            return True
        if iss.category not in ("drawing_2d", "title_block") and not _is_pure_2d_drawing_annotation_omission(iss):
            return True
    return False


def _parse_qa_issues_json_safe(raw_json: str) -> List[QAIssue]:
    """Best-effort parse of serialized TaskRecord.qa_issues_json into QAIssue items."""
    text = (raw_json or "").strip()
    if not text:
        return []
    try:
        loaded = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(loaded, list):
        return []
    parsed: List[QAIssue] = []
    for item in loaded:
        if not isinstance(item, dict):
            continue
        try:
            parsed.append(QAIssue.model_validate(item))
        except (ValueError, TypeError):
            continue
    return parsed


def evaluate_qa_report_acceptance(
    report: QAReport,
    *,
    mode: str = "3d_and_2d",
    threshold: int = 85,
) -> Tuple[bool, str]:
    """Evaluate a QAReport under the selected acceptance mode ('3d_and_2d' or '3d_only')."""
    if mode == "3d_only":
        if report.geometry_3d_score is not None:
            passed = (int(report.geometry_3d_score) >= int(threshold)) and (not _has_3d_critical_issue(report.issues))
            return (
                passed,
                f"通过(3D:{report.geometry_3d_score})" if passed else f"未通过(3D:{report.geometry_3d_score})",
            )
        passed = bool(report.passed) and (int(report.score) >= int(threshold)) and (not _has_3d_critical_issue(report.issues))
        return (passed, f"通过({report.score})" if passed else f"未通过({report.score})")
    passed = bool(report.passed)
    return (passed, f"通过({report.score})" if passed else f"未通过({report.score})")


def evaluate_task_qa_acceptance(
    task: TaskRecord,
    *,
    mode: str = "3d_and_2d",
    threshold: int = 85,
) -> Optional[Tuple[bool, str]]:
    """Re-evaluate a TaskRecord's QA acceptance status without calling any AI model.

    Returns None when the task should be left untouched (manual pass, transient,
    unscored, skipped, or failed QA execution).
    """
    status = (task.qa_status or "").strip()
    if status == "通过(人工)" or "[人工复核] 已手动标记通过。" in (task.qa_summary or ""):
        return None
    if status in _QA_UNSCORED_STATUSES or any(tok in status for tok in _QA_TRANSIENT_TOKENS):
        return None
    if task.qa_score is None and task.qa_3d_score is None:
        return None

    parsed_issues = _parse_qa_issues_json_safe(task.qa_issues_json)
    if mode == "3d_only":
        has_3d_crit = _has_3d_critical_issue(parsed_issues)
        if task.qa_3d_score is not None:
            passed = (int(task.qa_3d_score) >= int(threshold)) and (not has_3d_crit)
            return (
                passed,
                f"通过(3D:{task.qa_3d_score})" if passed else f"未通过(3D:{task.qa_3d_score})",
            )
        if task.qa_score is None:
            return None
        passed = (int(task.qa_score) >= int(threshold)) and (not has_3d_crit)
        return (passed, f"通过({task.qa_score})" if passed else f"未通过({task.qa_score})")

    if task.qa_score is None:
        return None
    has_any_critical = any(iss.severity == "critical" for iss in parsed_issues)
    passed = (int(task.qa_score) >= int(threshold)) and (not has_any_critical)
    return (passed, f"通过({task.qa_score})" if passed else f"未通过({task.qa_score})")
