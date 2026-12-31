"""Pure-Python headless bridge converting bp2sw TaskRecord/BlueprintSpec into mfg_quote PartItem models.

Zero PySide6 / shiboken6 / Qt dependencies.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bp2sw.excel_tracker import guess_drawing_no_from_filename, normalize_drawing_no
from bp2sw.project_store import COST_DIR_NAME
from bp2sw.schemas import BlueprintSpec, TaskRecord, is_task_non_part
from mfg_quote.ingestor import (
    _TOL_PATTERN,
    _detect_part_subtype,
    _extract_heat_treatment,
    _extract_surface_finish,
    _infer_part_type,
)
from mfg_quote.models import PartItem

_POS_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+")
_TAPPED_LABEL_RE = re.compile(r"(?:(?<![A-Za-z0-9])M\d+(?:\.\d+)?|攻丝|螺纹|丝孔)", re.IGNORECASE)
_COUNTERBORE_TOKENS = ("沉孔", "沉头", "⌴", "CBORE", "COUNTERBORE", "锪")
_TREAT_CLAUSE_SPLIT_RE = re.compile(r"[|；;，,。\n]+")
_TREAT_NEGATION_PREFIX_RE = re.compile(r"(?:无需|未注|不用|不得|不可|禁止|免去|不要|无|不|勿|免|禁)")
_BLANKET_NONE_RE = re.compile(r"^(?:无|无要求|无需处理|无处理|none|n/a|-|--)$", re.IGNORECASE)

_CAST_IRON_TOKENS = ("HT150", "HT200", "HT250", "HT300", "QT400", "QT450", "QT500", "QT600", "铸铁", "球墨", "灰铁")
_TUBE_MATERIAL_TOKENS = ("方钢管", "矩形钢管", "槽钢", "角钢", "工字钢", "焊管", "无缝管", "钢管", "型材")
_NONFERROUS_TOKENS = ("6061", "7075", "5052", "2024", "AL", "铝", "铜", "H62", "H59", "QSN", "黄铜", "青铜", "紫铜")

_EXTRA_HT_TOKENS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("HF52HRC", ("高频淬火", "高频表面淬火", "表面淬火", "高频")),
    ("CARB60", ("渗碳淬火", "渗碳", "60HRC")),
)
_EXTRA_SF_TOKENS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("镀锌", ("电镀锌", "镀白锌", "镀彩锌", "蓝白锌", "镀锌", "白锌", "彩锌")),
    ("镀硬铬", ("镀硬铬", "硬铬", "镀铬")),
    ("喷塑", ("静电喷塑", "粉末喷涂", "喷塑", "烤漆")),
)


def _positive_finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if (math.isfinite(fval) and fval > 0.0) else None
    text = str(val).strip()
    if not text:
        return None
    try:
        fval = float(text)
    except ValueError:
        return None
    return fval if (math.isfinite(fval) and fval > 0.0) else None


def _parse_positive_qty(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    if isinstance(val, float):
        if not math.isfinite(val) or val < 1.0:
            return None
        return max(1, int(round(val)))
    text = str(val).strip()
    if not text:
        return None
    m = _POS_NUM_RE.search(text.replace(",", ""))
    if not m:
        return None
    try:
        fval = float(m.group(0))
    except ValueError:
        return None
    if not math.isfinite(fval) or fval < 1.0:
        return None
    return max(1, int(round(fval)))


def _make_unique_drawing_no(base_drawing_no: str, used: set[str]) -> str:
    cand = base_drawing_no
    idx = 2
    while cand in used:
        cand = f"{base_drawing_no}#{idx}"
        idx += 1
    used.add(cand)
    return cand


def _make_unique_safe_id(drawing_no: str, used: set[str]) -> str:
    raw = str(drawing_no or "").strip().replace("/", "-").replace("\\", "-").replace(" ", "_")
    base = _SAFE_ID_RE.sub("_", raw).strip("_") or "part"
    cand = base
    idx = 2
    while cand in used:
        cand = f"{base}_{idx}"
        idx += 1
    used.add(cand)
    return cand


def _resolve_material_category(material: str, part_type: str, spec_category: str, part_name: str) -> str:
    mat_up = (material or "").strip().upper()
    if (
        spec_category == "profile_tube"
        or part_type == "tube"
        or any(tok in material for tok in _TUBE_MATERIAL_TOKENS)
        or any(tok in part_name for tok in ("方钢管", "矩形钢管", "槽钢", "角钢", "钢管"))
    ):
        return "型材件"
    if any(tok in mat_up for tok in _CAST_IRON_TOKENS):
        return "铸铁件"
    if any(
        (tok in mat_up if tok != "AL" else bool(re.search(r"(?<![A-Z])AL(?![A-Z])", mat_up)))
        for tok in _NONFERROUS_TOKENS
    ):
        return "有色金属"
    return "钢件"


def _match_positive_extra_tokens(
    text: str,
    token_table: Tuple[Tuple[str, Tuple[str, ...]], ...],
) -> List[str]:
    """Match extra treatment tokens clause-by-clause, skipping clauses negated before the keyword."""
    matched: List[str] = []
    if not text:
        return matched
    for clause in _TREAT_CLAUSE_SPLIT_RE.split(text):
        c = clause.strip()
        if not c:
            continue
        for code, kws in token_table:
            if code in matched:
                continue
            for kw in kws:
                idx = c.find(kw)
                if idx < 0:
                    continue
                if _TREAT_NEGATION_PREFIX_RE.search(c[:idx]):
                    continue
                matched.append(code)
                break
    return matched


def _extract_treatments_from_spec(spec: Optional[BlueprintSpec]) -> Tuple[str, str, bool, bool]:
    if spec is None:
        return "", "", False, False
    explicit_raw = (spec.heat_treatment or "").strip()
    notes_blob = "；".join(n.strip() for n in spec.technical_notes if str(n or "").strip())

    blanket_none = bool(explicit_raw and _BLANKET_NONE_RE.match(explicit_raw))

    ht_field_parts: List[str] = []
    sf_field_parts: List[str] = []
    if explicit_raw and not blanket_none:
        for clause in _TREAT_CLAUSE_SPLIT_RE.split(explicit_raw):
            c = clause.strip()
            if not c:
                continue
            ht_from_clause = _extract_heat_treatment(c, explicit_field=c)
            if ht_from_clause:
                ht_field_parts.extend(tok.strip() for tok in ht_from_clause.split("/") if tok.strip())
            sf_from_clause = _extract_surface_finish(c, explicit_field=c)
            if sf_from_clause:
                sf_field_parts.extend(tok.strip() for tok in sf_from_clause.split(" / ") if tok.strip())
        for code in _match_positive_extra_tokens(explicit_raw, _EXTRA_HT_TOKENS):
            if code not in ht_field_parts:
                ht_field_parts.append(code)
        for code in _match_positive_extra_tokens(explicit_raw, _EXTRA_SF_TOKENS):
            if code not in sf_field_parts:
                sf_field_parts.append(code)

    ht_exempt = (
        blanket_none
        or any(
            tok in explicit_raw
            for tok in ("无热处理", "未注热处理", "无焊后热处理", "无需热处理", "不热处理", "随焊接件")
        )
        or (
            explicit_raw.startswith("无")
            and not ht_field_parts
            and not any(
                tok in explicit_raw
                for tok in ("表面处理", "发蓝", "发黑", "喷漆", "涂装", "镀锌", "喷塑", "镀铬")
            )
        )
    )
    sf_exempt = (
        blanket_none
        or any(
            tok in explicit_raw
            for tok in (
                "无表面处理",
                "未注表面处理",
                "无需表面处理",
                "不表面处理",
                "不发蓝",
                "无发蓝",
                "免涂装",
                "不喷漆",
            )
        )
        or (
            explicit_raw.startswith("无")
            and not sf_field_parts
            and not any(
                tok in explicit_raw
                for tok in ("热处理", "调质", "淬火", "退火", "时效", "渗碳")
            )
        )
    )

    ht_parts: List[str] = [] if ht_exempt else list(ht_field_parts)
    if not ht_exempt and notes_blob:
        if not ht_parts:
            ht_from_notes = _extract_heat_treatment(notes_blob)
            if ht_from_notes:
                ht_parts.extend(tok.strip() for tok in ht_from_notes.split("/") if tok.strip())
        for code in _match_positive_extra_tokens(notes_blob, _EXTRA_HT_TOKENS):
            if code not in ht_parts:
                ht_parts.append(code)

    sf_parts: List[str] = [] if sf_exempt else list(sf_field_parts)
    if not sf_exempt and notes_blob:
        if not sf_parts:
            sf_from_notes = _extract_surface_finish(notes_blob)
            if sf_from_notes:
                sf_parts.extend(tok.strip() for tok in sf_from_notes.split(" / ") if tok.strip())
        for code in _match_positive_extra_tokens(notes_blob, _EXTRA_SF_TOKENS):
            if code not in sf_parts:
                sf_parts.append(code)

    ht_str = " / ".join(dict.fromkeys(ht_parts))
    sf_str = " / ".join(dict.fromkeys(sf_parts))
    explicit_ht = bool(explicit_raw or ht_str)
    explicit_sf = bool(explicit_raw or sf_str)
    return ht_str, sf_str, explicit_ht, explicit_sf


def _extract_spec_geometry(
    spec: Optional[BlueprintSpec],
    *,
    drawing_no: str,
    name: str,
    material: str,
) -> Tuple[str, str, Dict[str, float], str, str]:
    """Return (part_type, part_subtype, geometry_dims, features_summary, tolerances)."""
    dims: Dict[str, float] = {}
    feats: List[str] = []
    tols: List[str] = []

    if spec is None:
        cat_guess = _resolve_material_category(material, "", "", name)
        ptype = _infer_part_type(drawing_no, name, cat_guess, material, is_weldment=False)
        return ptype, "", dims, "", ""

    tech_blob = "；".join(spec.technical_notes)
    tols.extend(_TOL_PATTERN.findall(tech_blob))

    def _fill_plate() -> Tuple[str, str]:
        assert spec.plate is not None
        pl = spec.plate
        if pl.length_mm > 0:
            dims["length_mm"] = float(pl.length_mm)
        if pl.width_mm > 0:
            dims["width_mm"] = float(pl.width_mm)
        if pl.thickness_mm > 0:
            dims["thickness_mm"] = float(pl.thickness_mm)
        hole_cnt = len(pl.holes)
        slot_cnt = len(pl.slots)
        dims["hole_count"] = float(hole_cnt)
        dims["slot_count"] = float(slot_cnt)
        if slot_cnt > 0:
            dims["cutout_count"] = float(slot_cnt)
        hole_dias = [float(h.diameter_mm) for h in pl.holes if h.diameter_mm > 0]
        if hole_dias:
            dims["min_hole_d"] = min(hole_dias)
        tapped = 0
        has_cbore = False
        for h in pl.holes:
            lbl = (h.label or "").strip()
            if lbl:
                if _TAPPED_LABEL_RE.search(lbl):
                    tapped += 1
                if any(tok in lbl.upper() for tok in _COUNTERBORE_TOKENS):
                    has_cbore = True
        if tapped > 0:
            dims["tapped_hole_count"] = float(tapped)
            dims["threaded"] = 1.0
        if has_cbore:
            dims["has_counterbore"] = 1.0
        feats.append(f"平板 {pl.length_mm:g}×{pl.width_mm:g}×t{pl.thickness_mm:g}mm")
        if hole_cnt > 0:
            feats.append(f"{hole_cnt}处孔" + (f"(含{tapped}处螺纹)" if tapped else ""))
        if slot_cnt > 0:
            feats.append(f"{slot_cnt}处长圆槽")
        if pl.corner_chamfer_mm > 0:
            feats.append(f"倒角C{pl.corner_chamfer_mm:g}")
        if pl.corner_fillet_mm > 0:
            feats.append(f"圆角R{pl.corner_fillet_mm:g}")
        return "plate", ""

    def _fill_shaft() -> Tuple[str, str]:
        assert spec.shaft_or_bolt is not None
        sb = spec.shaft_or_bolt
        step_dias = [float(s.diameter_mm) for s in sb.steps if s.diameter_mm > 0]
        outer_d = max(step_dias) if step_dias else 0.0
        total_len = float(sb.total_length_mm) if sb.total_length_mm > 0 else sum(
            float(s.length_mm) for s in sb.steps if s.length_mm > 0
        )
        if outer_d > 0:
            dims["outer_d"] = outer_d
        if total_len > 0:
            dims["total_length"] = total_len
        if sb.bore_diameter_mm > 0:
            dims["bore_d"] = float(sb.bore_diameter_mm)
        dims["step_count"] = float(len(sb.steps))

        thread_steps = [
            s for s in sb.steps if s.is_threaded or bool((s.thread_spec or "").strip())
        ]
        end_hole_cnt = sum(max(1, int(eh.count)) for eh in sb.end_bolt_holes)
        end_thread_cnt = sum(
            max(1, int(eh.count)) for eh in sb.end_bolt_holes if bool((eh.thread_spec or "").strip())
        )
        radial_cnt = len(sb.radial_holes)
        total_threads = len(thread_steps) + end_thread_cnt
        total_holes = end_hole_cnt + radial_cnt

        dims["threaded"] = 1.0 if total_threads > 0 else 0.0
        if total_threads > 0:
            dims["thread_count"] = float(total_threads)
        if total_holes > 0:
            dims["hole_count"] = float(total_holes)

        has_keyway_note = "键槽" in tech_blob
        kw_count = len(sb.wrench_flats) + (1 if has_keyway_note else 0)
        dims["keyway"] = 1.0 if kw_count > 0 else 0.0
        if kw_count > 0:
            dims["keyway_count"] = float(kw_count)

        for s in sb.steps:
            if s.tolerance and s.tolerance.strip():
                tols.append(f"Ø{s.diameter_mm:g}{s.tolerance.strip()}")
        feats.append(f"轴/回转件 Ø{outer_d:g}×{total_len:g}mm({len(sb.steps)}段)")
        if total_threads > 0:
            t_specs = [
                (s.thread_spec or "外螺纹").strip() for s in thread_steps
            ] + [
                (eh.thread_spec or "").strip() for eh in sb.end_bolt_holes if (eh.thread_spec or "").strip()
            ]
            feats.append("螺纹:" + "/".join(dict.fromkeys(t_specs)))
        if sb.wrench_flats:
            feats.append(f"{len(sb.wrench_flats)}处扳手扁方")
        if total_holes > 0:
            feats.append(f"{total_holes}处端面/径向孔")
        subtype = _detect_part_subtype("shaft_revolve", name, dims)
        return "shaft_revolve", subtype

    def _fill_pulley() -> Tuple[str, str]:
        assert spec.v_pulley is not None
        vp = spec.v_pulley
        if vp.outer_diameter_mm > 0:
            dims["outer_d"] = float(vp.outer_diameter_mm)
        if vp.total_width_mm > 0:
            dims["total_length"] = float(vp.total_width_mm)
        if vp.rim_width_mm > 0:
            dims["rim_width"] = float(vp.rim_width_mm)
        if vp.bore_diameter_mm > 0:
            dims["bore_d"] = float(vp.bore_diameter_mm)
        dims["groove_count"] = float(max(1, int(vp.groove_count)))
        has_kw = vp.keyway_width_mm > 0
        dims["keyway"] = 1.0 if has_kw else 0.0
        dims["keyway_count"] = 1.0 if has_kw else 0.0

        if vp.bore_diameter_mm > 0 and vp.bore_tolerance:
            tols.append(f"Ø{vp.bore_diameter_mm:g}{vp.bore_tolerance}")
        if has_kw and vp.keyway_width_tol:
            tols.append(f"键槽{vp.keyway_width_mm:g}{vp.keyway_width_tol}")
        feats.append(
            f"{vp.groove_count}槽V带轮 Ø{vp.outer_diameter_mm:g}×{vp.total_width_mm:g}mm"
            f"(内孔Ø{vp.bore_diameter_mm:g})"
        )
        if has_kw:
            feats.append(f"内孔键槽b={vp.keyway_width_mm:g}")
        return "pulley", ""

    def _fill_bushing() -> Tuple[str, str]:
        assert spec.bushing_or_flange is not None
        bf = spec.bushing_or_flange
        if bf.outer_diameter_mm > 0:
            dims["outer_d"] = float(bf.outer_diameter_mm)
        if bf.total_length_mm > 0:
            dims["total_length"] = float(bf.total_length_mm)
        if bf.bore_diameter_mm > 0:
            dims["bore_d"] = float(bf.bore_diameter_mm)
        if bf.bolt_hole_count > 0:
            dims["hole_count"] = float(bf.bolt_hole_count)
        if bf.bolt_circle_diameter_mm > 0:
            dims["pcd_mm"] = float(bf.bolt_circle_diameter_mm)
        subtype = _detect_part_subtype("shaft_revolve", name, dims) or "bushing_ring"
        feats.append(f"套/法兰 Ø{bf.outer_diameter_mm:g}×{bf.total_length_mm:g}mm")
        if bf.bore_diameter_mm > 0:
            feats.append(f"内孔Ø{bf.bore_diameter_mm:g}")
        if bf.bolt_hole_count > 0:
            feats.append(f"{bf.bolt_hole_count}×Ø{bf.bolt_hole_diameter_mm:g}(PCD{bf.bolt_circle_diameter_mm:g})")
        return "shaft_revolve", subtype

    def _fill_tube() -> Tuple[str, str]:
        assert spec.profile_tube is not None
        pt = spec.profile_tube
        if pt.length_mm > 0:
            dims["length_mm"] = float(pt.length_mm)
        if pt.width_mm > 0:
            dims["width_mm"] = float(pt.width_mm)
        if pt.height_mm > 0:
            dims["height_mm"] = float(pt.height_mm)
        if pt.wall_thickness_mm > 0:
            dims["wall_thickness_mm"] = float(pt.wall_thickness_mm)
            dims["thickness_mm"] = float(pt.wall_thickness_mm)
        dims["hole_count"] = float(len(pt.holes))
        feats.append(
            f"型材({pt.profile_type}) {pt.width_mm:g}×{pt.height_mm:g}×t{pt.wall_thickness_mm:g} L={pt.length_mm:g}mm"
        )
        if pt.holes:
            feats.append(f"{len(pt.holes)}处孔")
        return "tube", ""

    cat = spec.category
    if cat == "plate_with_holes" and spec.plate is not None:
        ptype, psub = _fill_plate()
    elif cat == "shaft_or_bolt" and spec.shaft_or_bolt is not None:
        ptype, psub = _fill_shaft()
    elif cat == "v_pulley" and spec.v_pulley is not None:
        ptype, psub = _fill_pulley()
    elif cat == "bushing_or_flange" and spec.bushing_or_flange is not None:
        ptype, psub = _fill_bushing()
    elif cat == "profile_tube" and spec.profile_tube is not None:
        ptype, psub = _fill_tube()
    else:
        # custom_script or missing sub-spec: preserve any attached sub-spec from rework promotion
        if spec.plate is not None:
            ptype, psub = _fill_plate()
        elif spec.shaft_or_bolt is not None:
            ptype, psub = _fill_shaft()
        elif spec.v_pulley is not None:
            ptype, psub = _fill_pulley()
        elif spec.bushing_or_flange is not None:
            ptype, psub = _fill_bushing()
        elif spec.profile_tube is not None:
            ptype, psub = _fill_tube()
        else:
            cat_guess = _resolve_material_category(material, "", cat, name)
            ptype = _infer_part_type(drawing_no, name, cat_guess, material, is_weldment=False)
            psub = ""
        summary_txt = (spec.custom_geometry_summary or "").strip()
        if summary_txt:
            compact = re.sub(r"\s+", " ", summary_txt)
            feats.append(compact[:180])

    features_summary = "；".join(dict.fromkeys(f for f in feats if f))
    tolerances = "；".join(dict.fromkeys(t for t in tols if t))
    return ptype, psub, dims, features_summary, tolerances


def task_records_to_part_items(
    tasks: Sequence[TaskRecord],
    *,
    bom_data: Optional[Dict[str, Dict]] = None,
) -> List[PartItem]:
    """Convert bp2sw TaskRecord list into mfg_quote PartItem list, skipping non-part drawings."""
    norm_bom: Dict[str, Dict[str, Any]] = {}
    if bom_data:
        for k, entry in bom_data.items():
            if not isinstance(entry, dict):
                continue
            nk = normalize_drawing_no(k)
            if nk:
                norm_bom[nk] = entry
            raw_dno = str(entry.get("drawing_number") or "").strip()
            if raw_dno:
                nd = normalize_drawing_no(raw_dno)
                if nd and nd not in norm_bom:
                    norm_bom[nd] = entry

    used_drawing_nos: set[str] = set()
    used_safe_ids: set[str] = set()
    parts: List[PartItem] = []

    for task in tasks:
        if is_task_non_part(task):
            continue

        spec = task.get_spec()
        src_path = (task.source_path or task.image_path or "").strip()
        file_stem = guess_drawing_no_from_filename(src_path) if src_path else ""

        base_drawing_no = (
            (task.drawing_number or "").strip()
            or (spec.drawing_number.strip() if spec is not None and spec.drawing_number else "")
            or file_stem
            or (task.task_id or "").strip()
            or f"PART-{len(parts) + 1:03d}"
        )

        bom_entry: Dict[str, Any] = {}
        for cand_key in (
            task.drawing_number,
            spec.drawing_number if spec is not None else "",
            base_drawing_no,
            file_stem,
        ):
            nk = normalize_drawing_no(cand_key)
            if nk and nk in norm_bom:
                bom_entry = norm_bom[nk]
                break

        drawing_no = _make_unique_drawing_no(base_drawing_no, used_drawing_nos)
        safe_id = _make_unique_safe_id(drawing_no, used_safe_ids)

        name = (
            (task.part_name or "").strip()
            or (spec.part_name.strip() if spec is not None and spec.part_name else "")
            or str(bom_entry.get("part_name") or "").strip()
            or file_stem
            or drawing_no
        )
        material = (
            (task.material or "").strip()
            or (spec.material.strip() if spec is not None and spec.material else "")
            or str(bom_entry.get("material") or "").strip()
            or "Q235-A"
        )
        qty = (
            _parse_positive_qty(task.bom_qty)
            or _parse_positive_qty(bom_entry.get("qty"))
            or 1
        )

        # Unit weight precedence:
        # 1. SW 3D calculated_mass_kg  2. task.bom_weight_kg  3. BOM dict weight  4. spec.blueprint_weight_kg  5. 0.0
        sw_mass = _positive_finite_float(task.calculated_mass_kg)
        task_bom_wt = _positive_finite_float(task.bom_weight_kg)
        dict_bom_wt = _positive_finite_float(bom_entry.get("weight_kg"))
        spec_wt = _positive_finite_float(spec.blueprint_weight_kg) if spec is not None else None

        verified_weight_kg: Optional[float] = None
        nominal_weight_kg: float = 0.0
        if sw_mass is not None:
            verified_weight_kg = round(sw_mass, 4)
            nominal_weight_kg = round(task_bom_wt or dict_bom_wt or spec_wt or 0.0, 4)
            weight_source = "SW 3D实测质量"
        elif task_bom_wt is not None:
            nominal_weight_kg = round(task_bom_wt, 4)
            weight_source = "BOM清单单重"
        elif dict_bom_wt is not None:
            nominal_weight_kg = round(dict_bom_wt, 4)
            weight_source = "BOM清单单重"
        elif spec_wt is not None:
            nominal_weight_kg = round(spec_wt, 4)
            weight_source = "图纸标题栏单重"
        else:
            nominal_weight_kg = 0.0
            weight_source = "未提供单重"

        spec_category = spec.category if spec is not None else ""
        part_type, part_subtype, dims, features_summary, tolerances = _extract_spec_geometry(
            spec,
            drawing_no=drawing_no,
            name=name,
            material=material,
        )
        if not features_summary and task.notes.strip():
            features_summary = task.notes.strip()[:160]

        category = _resolve_material_category(material, part_type, spec_category, name)
        roughness = (
            spec.default_roughness.strip()
            if (spec is not None and (spec.default_roughness or "").strip())
            else "Ra12.5"
        )
        heat_treat, surface_finish, explicit_ht, explicit_sf = _extract_treatments_from_spec(spec)
        tech_notes = list(spec.technical_notes) if spec is not None else []

        bp_path = (
            task.image_path
            if (task.image_path and os.path.isfile(task.image_path))
            else None
        )
        module_group = task.effective_group()
        tags = list(task.tags)
        has_3d = bool(task.part_path and os.path.exists(task.part_path))

        verify_bits = [
            f"单重来源: {weight_source}",
            "3D模型: 已生成(.SLDPRT)" if has_3d else "3D模型: 未生成",
        ]
        if drawing_no != base_drawing_no:
            verify_bits.append(f"原图号重复已区分: {base_drawing_no}")
        if spec_category:
            verify_bits.append(f"图纸类别: {spec_category}")
        if tags:
            verify_bits.append("标签: " + ", ".join(tags))

        parts.append(
            PartItem(
                drawing_no=drawing_no,
                safe_id=safe_id,
                name=name,
                module=module_group or "通用模块",
                category=category,
                material=material,
                qty=qty,
                nominal_weight_kg=nominal_weight_kg,
                verified_weight_kg=verified_weight_kg,
                features_summary=features_summary,
                tolerances=tolerances,
                roughness=roughness,
                heat_treatment=heat_treat,
                surface_finish=surface_finish,
                upright_image=bp_path,
                blueprint_path=bp_path,
                part_type=part_type,
                part_subtype=part_subtype,
                geometry_dims=dims,
                tech_notes=tech_notes,
                verification_notes=" | ".join(verify_bits),
                has_json_spec=spec is not None,
                explicit_heat_treat_in_json=explicit_ht,
                explicit_surface_treat_in_json=explicit_sf,
                weight_source=weight_source,
                spec_category=spec_category,
                module_group=module_group,
                tags=tags,
                has_3d_model=has_3d,
            )
        )

    return parts


def resolve_quote_workspace_dir(
    *,
    active_package_root: Optional[Path | str],
    output_dir: str,
) -> Path:
    """Resolve the shared `04_工艺与报价_Cost` archive directory for package or folder mode."""
    if active_package_root is not None and str(active_package_root).strip():
        return Path(active_package_root) / COST_DIR_NAME
    return Path(output_dir) / COST_DIR_NAME
