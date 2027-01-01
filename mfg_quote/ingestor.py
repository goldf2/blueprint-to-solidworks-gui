"""BOM Excel ingestion, JSON blueprint spec merging, purchased BOM loading, validation, and review persistence."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    import openpyxl

from mfg_quote import ALL_STEP_WORKCENTERS, REVIEW_STATUS_OPTIONS, SUBCONTRACT_WORKCENTERS, WORKCENTER_ORDER
from mfg_quote.models import (
    AuditFinding,
    EquipmentPreset,
    PartItem,
    PartReviewOverride,
    ProcessStep,
    PurchasedItem,
    ShopRatesConfig,
)


_EXCEL_ERROR_TOKENS = ("#REF!", "#N/A", "#DIV/0!", "#VALUE!", "#NAME?", "#NUM!")
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_TOL_PATTERN = re.compile(
    r"(?:H\d|J\d|js\d|h\d|k\d|g\d|f\d|±\s*\d+(?:\.\d+)?|平行度[^\s，,;；]*|平面[度精度][^\s，,;；]*|垂直度[^\s，,;；]*|同轴度[^\s，,;；]*|Ø?\d+\.?\d*[HJhjksgf]\d)",
    re.IGNORECASE,
)
_POST_WELD_TOKENS = (
    "post_weld",
    "焊后加工",
    "焊前不精镗",
    "焊后配钻",
    "焊后与主板同钻同攻",
    "焊后与",
    "焊后钻攻",
    "焊后精镗",
    "焊后镗",
    "焊后统一精加工",
    "焊后按总图",
)


@dataclass(frozen=True)
class _Sheet2Row:
    row: int
    drawing_no: str
    name: str
    category: str
    material: str
    qty: Optional[int]
    weight_kg: Optional[float]
    process_type: str
    hours_val: Optional[float]
    hours_raw: Optional[str]
    mat_cost: Optional[float]
    mach_cost: Optional[float]
    remarks: str


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        if val == 0:
            return ""
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(val).strip()
    s = str(val).strip()
    if s == "0":
        return ""
    return s


def _normalize_drawing_no(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def _safe_id(drawing_no: str) -> str:
    return drawing_no.replace("/", "-").replace("\\", "-").replace(" ", "_")


def _parse_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    text = str(val).strip()
    if not text or text.startswith("=") or any(tok in text for tok in _EXCEL_ERROR_TOKENS):
        return None
    m = _NUM_RE.search(text.replace(",", ""))
    if not m:
        return None
    fval = float(m.group(0))
    return fval if math.isfinite(fval) else None


def _parse_int(val: Any) -> Optional[int]:
    num = _parse_float(val)
    if num is None:
        return None
    return int(round(num))


def _extract_ht_tokens_from_clause(clause: str, *, allow_generic_temper: bool = True) -> List[str]:
    found: List[str] = []
    upper = clause.upper()
    if "T265" in upper:
        found.append("T265")
    if "T235" in upper or (allow_generic_temper and "调质" in clause and "T265" not in upper):
        found.append("T235")
    if "48HRC" in upper:
        found.append("48HRC")
    if "42HRC" in upper:
        found.append("42HRC")
    if any(k in clause for k in ("去应力", "消除焊接应力", "退火", "时效")):
        found.append("去应力退火")
    return found


def _extract_heat_treatment(
    text: str,
    *,
    explicit_field: Optional[str] = None,
    is_weldment: bool = False,
) -> str:
    """Extract part-own heat treatment without double-counting parent/child treatments."""
    if explicit_field is not None:
        raw = explicit_field.strip()
        if not raw:
            return ""
        # Explicit exemptions: starts with "无", "无焊后热处理", or "随焊接件" (parent bills HT)
        if raw.startswith("无") or "无焊后热处理" in raw or "随焊接件" in raw:
            return ""
        # Weldment parent describing child's HT (e.g. "子件 42212/01 调质 T265；建议焊后消除焊接应力")
        if is_weldment and ("子件" in raw or "焊前调质" in raw):
            if any(k in raw for k in ("去应力", "消除焊接应力", "退火", "时效")):
                return "去应力退火"
            return ""
        allow_generic = "T265" not in raw.upper()
        return " / ".join(dict.fromkeys(_extract_ht_tokens_from_clause(raw, allow_generic_temper=allow_generic)))

    # Fallback: parse free-form notes clause-by-clause
    found: List[str] = []
    allow_generic = "T265" not in text.upper()
    clauses = [c.strip() for c in re.split(r"[|；;。\n]+", text) if c.strip()]
    for clause in clauses:
        if any(neg in clause for neg in ("未注热处理", "无热处理", "无焊后热处理", "随焊接件")):
            continue
        if is_weldment:
            # Skip child-component descriptions (or explicit child drawing numbers like 42212/01)
            is_child_desc = (
                any(tok in clause for tok in ("子件", "子零件", "组焊而成", "焊合", "焊前调质"))
                or bool(re.search(r"\d{5}/\d{2}", clause))
            )
            if is_child_desc:
                # Only allow stress-relief extraction if explicitly requested after welding
                if any(k in clause for k in ("焊后去应力", "消除焊接应力", "焊后退火")):
                    found.append("去应力退火")
                continue
            if "无时效" in clause or "无退火" in clause:
                # Check if a later sub-clause overrides ("但在实际制造...必须计入...去应力")
                if "必须计入" in clause and ("去应力" in clause or "退火" in clause):
                    found.append("去应力退火")
                continue
            found.extend(_extract_ht_tokens_from_clause(clause, allow_generic_temper=allow_generic))
        else:
            found.extend(_extract_ht_tokens_from_clause(clause, allow_generic_temper=allow_generic))

    return " / ".join(dict.fromkeys(found))


def _extract_surface_finish(
    text: str,
    *,
    explicit_field: Optional[str] = None,
    is_weldment: bool = False,
    drawing_no: str = "",
) -> str:
    """Extract part-own surface finish without double-counting child bluing onto weldment parents."""
    # Precision machined crank disc weldment 42206 is machined all over after T235, not painted
    is_machined_crank_weldment = is_weldment and drawing_no == "42206"

    if explicit_field is not None:
        raw = explicit_field.strip()
        if not raw:
            if is_weldment and not is_machined_crank_weldment:
                return "喷漆/防锈"
            return ""
        if raw.startswith("无"):
            return ""
        if is_weldment:
            if is_machined_crank_weldment and "喷漆" not in raw and "涂装" not in raw:
                return ""
            # Never inherit child bluing ("子件 42213/04 图注发蓝") onto weldment parent
            if "喷漆" in raw or "涂装" in raw or "防锈" in raw or "图纸未注明" in raw or "子件" in raw:
                return "喷漆/防锈"
            return "喷漆/防锈"
        found: List[str] = []
        if "发蓝" in raw or "发黑" in raw:
            found.append("发蓝")
        if "喷漆" in raw or "涂装" in raw or "防锈" in raw:
            found.append("喷漆/防锈")
        return " / ".join(dict.fromkeys(found))

    found_notes: List[str] = []
    clauses = [c.strip() for c in re.split(r"[|；;。\n]+", text) if c.strip()]
    for clause in clauses:
        if any(
            neg in clause
            for neg in ("未注发蓝", "未注热处理与发蓝", "未注表面处理", "未注热处理与表面处理", "无表面处理")
        ):
            continue
        if is_weldment:
            if "子件" in clause:
                continue
            if any(k in clause for k in ("喷漆", "涂装", "防锈", "底漆", "面漆")):
                found_notes.append("喷漆/防锈")
        else:
            has_blue = "发蓝" in clause or "发黑" in clause
            if has_blue:
                found_notes.append("发蓝")
            if "喷漆" in clause or "涂装" in clause or ("防锈" in clause and not has_blue):
                found_notes.append("喷漆/防锈")

    if is_weldment and not found_notes and not is_machined_crank_weldment:
        found_notes.append("喷漆/防锈")
    return " / ".join(dict.fromkeys(found_notes))


def _normalize_part_type(
    raw_part_type: str,
    drawing_no: str,
    name: str,
    category: str,
    material: str,
    is_weldment: bool,
    process_type: str = "",
) -> str:
    if is_weldment:
        return "weldment"
    pt = (raw_part_type or "").strip().lower()
    if pt == "custom":
        if (
            drawing_no == "42238/02"
            or any(k in material for k in ("槽钢", "方钢管", "矩形钢管", "焊管", "钢管"))
            or any(k in name for k in ("槽钢", "钢管", "管"))
            or category == "型材件"
        ):
            return "tube"
        return "plate"
    if pt in ("pulley", "shaft_revolve", "gear", "housing", "plate", "tube", "weldment"):
        return pt
    return _infer_part_type(drawing_no, name, category, material, is_weldment, process_type)


def _infer_part_type(
    drawing_no: str,
    name: str,
    category: str,
    material: str,
    is_weldment: bool,
    process_type: str = "",
) -> str:
    if is_weldment:
        return "weldment"
    if "皮带轮" in name or "带轮" in name:
        return "pulley"
    if any(k in material for k in ("方钢管", "矩形钢管", "槽钢", "焊管", "钢管")) or any(
        k in name for k in ("钢管", "槽钢", "管")
    ) or category == "型材件":
        return "tube"
    if name in ("轮", "齿轮", "星轮") or "铣齿" in process_type:
        return "gear"
    if any(k in name for k in ("轴承座", "支架", "电动机座")) or (name == "接手" and drawing_no == "42222"):
        return "housing"
    if any(k in name for k in ("轴", "螺栓", "螺轴", "螺杆", "螺套", "定位套", "套", "法兰盘", "垫")):
        return "shaft_revolve"
    if any(k in name for k in ("板", "导轨", "滑板头", "块", "挡板", "接手")):
        return "plate"
    return "plate"


def _detect_part_subtype(
    part_type: str,
    name: str,
    dims: Dict[str, float],
) -> str:
    """Classify shaft_revolve subtypes: crank_disc, washer_disc, bushing_ring."""
    if part_type != "shaft_revolve":
        return ""
    od = dims.get("outer_d", 0.0)
    length = dims.get("total_length", 0.0)
    bore_d = dims.get("bore_d", 0.0)
    pw_bore_d = dims.get("post_weld_bore_d", 0.0)

    # 1. Heavy stepped hub / crank disc (e.g., 42206/01 Ø260×80)
    if od >= 150.0 and length > 0.0 and length <= 0.6 * od:
        return "crank_disc"

    # 2. Thin circular washer / pad (e.g., 42202/03 Ø26×6, 42207 Ø50×6)
    is_sleeve_or_flange_name = any(k in name for k in ("套", "法兰", "座", "曲盘"))
    if name in ("垫", "垫圈", "垫片"):
        return "washer_disc"
    if (
        od > 0.0
        and 0.0 < length <= 15.0
        and length <= 0.5 * od
        and not is_sleeve_or_flange_name
    ):
        return "washer_disc"

    # 3. Short hollow sleeve / flange (e.g., 42206/02, 42231, 42235, 42239/02)
    if (
        od > 0.0
        and 0.0 < length <= 1.2 * od
        and (bore_d > 0.0 or pw_bore_d > 0.0 or is_sleeve_or_flange_name)
    ):
        return "bushing_ring"

    return ""


def _infer_module(drawing_no: str, name: str, part_type: str) -> str:
    root = drawing_no.split("/", 1)[0]
    if root.startswith("4202"):
        return "M1_皮带轮传动组"
    if root == "42238":
        return "M6_主框架焊接组件"
    if root in ("42212", "42213", "42214", "42215", "42216", "42217"):
        return "M5_动静滑板焊接组件"
    if root in ("42224", "42225", "42226", "42227", "42228", "42211", "42223", "42201"):
        return "M4_导轨板与平板挡板"
    if root in ("42221", "42222", "42229", "42230", "42232", "42234"):
        return "M3_齿轮轴承座与接手"
    if root in ("42203", "42204", "42205", "42207", "42208", "42209", "42210", "42219", "42220", "42231", "42233", "42235"):
        return "M2_轴类螺栓与回转件"
    if root in ("42202", "42206", "42218", "42236", "42237", "42239"):
        return "M7_传动支架与辅助焊件"
    if part_type == "pulley":
        return "M1_皮带轮传动组"
    return "M8_其他零件"


def _read_sheet2_map(wb_val: openpyxl.Workbook) -> Dict[str, _Sheet2Row]:
    if "Sheet2" not in wb_val.sheetnames:
        return {}
    ws = wb_val["Sheet2"]
    result: Dict[str, _Sheet2Row] = {}
    for r in range(2, ws.max_row + 1):
        dno = _normalize_drawing_no(ws.cell(r, 2).value)
        if not dno:
            continue
        raw_h = ws.cell(r, 10).value
        hours_raw = str(raw_h).strip() if isinstance(raw_h, str) and raw_h.strip() else None
        result[dno] = _Sheet2Row(
            row=r,
            drawing_no=dno,
            name=_clean_str(ws.cell(r, 3).value),
            category=_clean_str(ws.cell(r, 4).value),
            material=_normalize_drawing_no(ws.cell(r, 5).value),
            qty=_parse_int(ws.cell(r, 6).value),
            weight_kg=_parse_float(ws.cell(r, 7).value),
            process_type=_clean_str(ws.cell(r, 9).value),
            hours_val=_parse_float(raw_h),
            hours_raw=hours_raw,
            mat_cost=_parse_float(ws.cell(r, 11).value),
            mach_cost=_parse_float(ws.cell(r, 12).value),
            remarks=_clean_str(ws.cell(r, 13).value),
        )
    return result


def _is_total_row(dno: str, name: str, row_formulas: List[Any]) -> bool:
    combined = f"{dno}{name}"
    if any(tok in combined for tok in ("合计", "总计", "小计")):
        return True
    if not dno and not name:
        for cell_val in row_formulas:
            if isinstance(cell_val, str) and "=SUM(" in cell_val.upper():
                return True
    return False


def _is_assembly_drawing_row(name: str, qty_raw: Any) -> bool:
    if "装配图" in name:
        return True
    if isinstance(qty_raw, str) and "张" in qty_raw:
        return True
    return False


def load_z25_bom_excel(xlsx_path: str | Path) -> List[PartItem]:
    """Load manufactured parts from Z25-20.xlsx (or compatible BOM workbook)."""
    path = Path(xlsx_path)
    if not path.exists():
        raise FileNotFoundError(f"BOM Excel 文件不存在: {path}")

    import openpyxl

    wb_val = openpyxl.load_workbook(path, data_only=True)
    wb_frm = openpyxl.load_workbook(path, data_only=False)
    try:
        if "Sheet1" not in wb_val.sheetnames:
            raise ValueError(f"工作簿缺少 Sheet1: {path}")
        ws_v = wb_val["Sheet1"]
        ws_f = wb_frm["Sheet1"]
        sheet2_map = _read_sheet2_map(wb_val)

        raw_rows: List[Dict[str, Any]] = []
        for r in range(2, ws_v.max_row + 1):
            dno = _normalize_drawing_no(ws_v.cell(r, 1).value)
            name = _clean_str(ws_v.cell(r, 2).value)
            qty_raw = ws_v.cell(r, 5).value
            row_formulas_gl = [ws_f.cell(r, c).value for c in range(7, 13)]

            if _is_total_row(dno, name, row_formulas_gl):
                if raw_rows:
                    break
                continue
            if not dno and not name:
                continue
            if not dno:
                continue
            if _is_assembly_drawing_row(name, qty_raw):
                continue

            qty_parsed = _parse_int(qty_raw)
            if qty_parsed is None or qty_parsed <= 0:
                continue

            h_val_cell = ws_v.cell(r, 8).value
            hours_raw = (
                str(h_val_cell).strip()
                if isinstance(h_val_cell, str) and h_val_cell.strip()
                else None
            )
            f_i = ws_f.cell(r, 9).value
            f_j = ws_f.cell(r, 10).value

            raw_rows.append(
                {
                    "excel_row": r,
                    "drawing_no": dno,
                    "name": name,
                    "category": _clean_str(ws_v.cell(r, 3).value) or "钢件",
                    "material": _normalize_drawing_no(ws_v.cell(r, 4).value) or "Q235-A",
                    "qty": qty_parsed,
                    "nominal_weight_kg": _parse_float(ws_v.cell(r, 6).value) or 0.0,
                    "orig_hours": _parse_float(h_val_cell),
                    "orig_hours_raw": hours_raw,
                    "orig_mat_cost": _parse_float(ws_v.cell(r, 9).value),
                    "orig_unit_mat_price": _parse_float(ws_v.cell(r, 10).value),
                    "orig_mach_cost": _parse_float(ws_v.cell(r, 11).value),
                    "orig_total_cost": _parse_float(ws_v.cell(r, 12).value),
                    "orig_process_type": _clean_str(ws_v.cell(r, 14).value),
                    "orig_remarks": _clean_str(ws_v.cell(r, 15).value),
                    "orig_formula_i": str(f_i) if isinstance(f_i, str) else None,
                    "orig_formula_j": str(f_j) if isinstance(f_j, str) else None,
                    "typo_normalized_from": None,
                }
            )

        # Normalize duplicate contextual typo (e.g., Row 26 '42213/03' between '42212/02' and '42212/04')
        dno_counts: Dict[str, int] = {}
        for row in raw_rows:
            dno_counts[row["drawing_no"]] = dno_counts.get(row["drawing_no"], 0) + 1
        existing_dnos = set(dno_counts.keys())

        for idx, row in enumerate(raw_rows):
            dno = row["drawing_no"]
            if dno_counts.get(dno, 0) > 1 and "/" in dno:
                prev_dno = raw_rows[idx - 1]["drawing_no"] if idx > 0 else ""
                next_dno = raw_rows[idx + 1]["drawing_no"] if idx + 1 < len(raw_rows) else ""
                if "/" in prev_dno and "/" in next_dno:
                    prev_prefix, _ = prev_dno.split("/", 1)
                    next_prefix, _ = next_dno.split("/", 1)
                    cur_prefix, cur_suffix = dno.split("/", 1)
                    if prev_prefix == next_prefix and prev_prefix != cur_prefix:
                        candidate = f"{prev_prefix}/{cur_suffix}"
                        if candidate not in existing_dnos:
                            row["typo_normalized_from"] = dno
                            row["drawing_no"] = candidate
                            existing_dnos.add(candidate)
                            dno_counts[dno] -= 1
                            s2_fix = sheet2_map.get(candidate)
                            if s2_fix is not None:
                                row["orig_process_type"] = s2_fix.process_type or row["orig_process_type"]
                                row["orig_remarks"] = s2_fix.remarks
                                if s2_fix.hours_val is not None:
                                    row["orig_hours"] = s2_fix.hours_val
                                if s2_fix.mach_cost is not None:
                                    row["orig_mach_cost"] = s2_fix.mach_cost

        parent_set = {
            row["drawing_no"].split("/", 1)[0]
            for row in raw_rows
            if "/" in row["drawing_no"]
        }

        parts: List[PartItem] = []
        for row in raw_rows:
            dno = row["drawing_no"]
            parent_dno = dno.split("/", 1)[0] if "/" in dno else None
            category = row["category"]
            material = row["material"]
            is_weldment = (
                category == "焊接件"
                or material == "焊接件"
                or dno in parent_set
            )

            s2 = sheet2_map.get(dno)
            missing_in_sheet2 = bool(sheet2_map) and (s2 is None)
            sheet2_wt = s2.weight_kg if s2 is not None else None
            sheet2_mat_cost = s2.mat_cost if s2 is not None else None

            nominal_wt = row["nominal_weight_kg"]
            verified_wt: Optional[float] = None
            if nominal_wt <= 0.0 and sheet2_wt is not None and sheet2_wt > 0.0:
                verified_wt = sheet2_wt

            combined_notes = f"{row['orig_process_type']} {row['orig_remarks']}"
            part_type = _infer_part_type(
                dno,
                row["name"],
                category,
                material,
                is_weldment,
                row["orig_process_type"],
            )
            heat_treat = _extract_heat_treatment(combined_notes, is_weldment=is_weldment)
            surface = _extract_surface_finish(combined_notes, is_weldment=is_weldment, drawing_no=dno)
            tols = "；".join(dict.fromkeys(_TOL_PATTERN.findall(row["orig_remarks"])))

            parts.append(
                PartItem(
                    drawing_no=dno,
                    safe_id=_safe_id(dno),
                    name=row["name"],
                    module=_infer_module(dno, row["name"], part_type),
                    category="焊接件" if is_weldment else category,
                    material=material,
                    qty=row["qty"],
                    is_weldment_parent=is_weldment,
                    parent_drawing_no=parent_dno,
                    nominal_weight_kg=nominal_wt,
                    verified_weight_kg=verified_wt,
                    orig_hours=row["orig_hours"],
                    orig_mat_cost=row["orig_mat_cost"],
                    orig_mach_cost=row["orig_mach_cost"],
                    orig_total_cost=row["orig_total_cost"],
                    features_summary=row["orig_remarks"] or row["orig_process_type"],
                    tolerances=tols,
                    roughness="Ra6.3" if ("精" in combined_notes or "0.02" in combined_notes) else "Ra12.5",
                    heat_treatment=heat_treat,
                    surface_finish=surface,
                    excel_row=row["excel_row"],
                    orig_unit_mat_price=row["orig_unit_mat_price"],
                    orig_process_type=row["orig_process_type"],
                    orig_remarks=row["orig_remarks"],
                    orig_hours_raw=row["orig_hours_raw"],
                    orig_formula_i=row["orig_formula_i"],
                    orig_formula_j=row["orig_formula_j"],
                    sheet2_weight_kg=sheet2_wt,
                    sheet2_mat_cost=sheet2_mat_cost,
                    missing_in_sheet2=missing_in_sheet2,
                    typo_normalized_from=row["typo_normalized_from"],
                    part_type=part_type,
                )
            )
        return parts
    finally:
        wb_val.close()
        wb_frm.close()


def _resolve_upright_image(
    spec_image: Optional[str],
    safe_id: str,
    drawing_no: str,
    blueprints_dir: Optional[Path],
) -> Optional[str]:
    if spec_image:
        cand = Path(spec_image)
        if cand.exists():
            return str(cand)
    if blueprints_dir is not None and blueprints_dir.exists():
        stem_candidates = [
            f"{safe_id}_upright.png",
            f"{drawing_no.replace('/', '-')}_upright.png",
            f"{drawing_no.replace('/', '_')}_upright.png",
            f"{safe_id}.png",
        ]
        for fname in stem_candidates:
            p = blueprints_dir / fname
            if p.exists():
                return str(p)
    return None


def _ingest_overall_dims_object(overall: Any, dims: Dict[str, float], part_type: str) -> None:
    """Populate dims from dict or 3-element list overall_dims/overall_dims_mm."""
    if isinstance(overall, list) and len(overall) >= 3:
        nums = [float(x) for x in overall[:3] if isinstance(x, (int, float))]
        if len(nums) == 3:
            if part_type == "shaft_revolve":
                dims.setdefault("total_length", max(nums))
                dims.setdefault("outer_d", sorted(nums)[1])
            else:
                sorted_desc = sorted(nums, reverse=True)
                dims.setdefault("length_mm", sorted_desc[0])
                dims.setdefault("width_mm", sorted_desc[1])
                dims.setdefault("thickness_mm", sorted_desc[2])
        return

    if not isinstance(overall, dict):
        return

    # Revolve outer_d / total_length
    for dk in ("outer_d", "max_outer_d"):
        val = overall.get(dk)
        if isinstance(val, (int, float)) and val > 0:
            dims.setdefault("outer_d", float(val))
    for lk in ("total_length_x", "total_length", "length_x"):
        val = overall.get(lk)
        if isinstance(val, (int, float)) and val > 0 and part_type == "shaft_revolve":
            dims.setdefault("total_length", float(val))

    # Box / plate / weldment L / W / T
    lx = (
        overall.get("length_x")
        or overall.get("length_mm")
        or overall.get("length_x_mm")
        or overall.get("length_y_mm")
        or overall.get("width_x")
        or overall.get("width_x_mm")
        or overall.get("x_width_mm")
        or overall.get("weldment_width_x_mm")
        or overall.get("weldment_body_width_mm")
    )
    wy = (
        overall.get("width_y")
        or overall.get("width_mm")
        or overall.get("width_y_mm")
        or overall.get("height_y")
        or overall.get("height_y_mm")
        or overall.get("y_height_mm")
        or overall.get("depth_y_mm")
        or overall.get("height_mm")
        or overall.get("body_height_y_mm")
    )
    hz = (
        overall.get("thickness_z")
        or overall.get("thickness_mm")
        or overall.get("z_thickness_mm")
        or overall.get("thickness_z_mm")
        or overall.get("height_z")
        or overall.get("height_z_mm")
        or overall.get("depth_z")
        or overall.get("depth_z_mm")
        or overall.get("z_depth_mm")
        or overall.get("plate_thickness_mm")
        or overall.get("body_thickness_z_mm")
        or overall.get("wall_thickness_mm")
    )
    if isinstance(lx, (int, float)) and lx > 0:
        dims.setdefault("length_mm", float(lx))
    if isinstance(wy, (int, float)) and wy > 0:
        dims.setdefault("width_mm", float(wy))
    if isinstance(hz, (int, float)) and hz > 0:
        dims.setdefault("thickness_mm", float(hz))
    if isinstance(overall.get("height_z_mm"), (int, float)):
        dims.setdefault("height_mm", float(overall["height_z_mm"]))


def _is_entry_post_weld(entry: Dict[str, Any]) -> bool:
    blob = " ".join(
        str(entry.get(k) or "")
        for k in ("stage", "note", "count_label", "status", "roughness", "desc", "machining_stage")
    ).lower()
    if entry.get("post_weld") is True:
        return True
    return any(tok in blob for tok in ("post_weld", "焊后", "焊前不"))


def _detect_post_weld_deferred(
    data: Dict[str, Any],
    geom: Dict[str, Any],
    notes: List[str],
    blank_hint: str,
    is_weldment: bool,
) -> Tuple[bool, str]:
    """Detect features deferred until after welding (for weldment child parts)."""
    if is_weldment:
        return False, ""

    reasons: List[str] = []
    for n in notes:
        if any(tok in n.lower() for tok in _POST_WELD_TOKENS):
            reasons.append(n.strip()[:90])
    if blank_hint and any(tok in blank_hint.lower() for tok in _POST_WELD_TOKENS):
        reasons.append(blank_hint.strip()[:90])
    ht_raw = str(data.get("heat_treatment") or "")
    if "随焊接件" in ht_raw:
        reasons.append(ht_raw.strip()[:80])

    if isinstance(geom, dict):
        bore = geom.get("bore")
        if isinstance(bore, dict) and _is_entry_post_weld(bore):
            reasons.append("内孔焊后精加工")
        for key in ("threads", "holes", "segments"):
            items = geom.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        if item.get("post_weld_bore_d") is not None or _is_entry_post_weld(item):
                            lbl = str(item.get("count_label") or item.get("spec") or item.get("desc") or "焊后加工特征")
                            reasons.append(lbl[:80])
                            break

    deduped = list(dict.fromkeys(r for r in reasons if r))
    return bool(deduped), "；".join(deduped[:3])


def _extract_z25_geometry_dims(
    part_type: str,
    geom: Dict[str, Any],
    top_overall: Any = None,
) -> Tuple[Dict[str, float], List[str], List[str]]:
    dims: Dict[str, float] = {}
    features: List[str] = []
    tols: List[str] = []

    if isinstance(geom, dict):
        for key_src, key_dst in (
            ("length_mm", "length_mm"),
            ("width_mm", "width_mm"),
            ("height_mm", "height_mm"),
            ("thickness_mm", "thickness_mm"),
            ("plate_thickness_mm", "thickness_mm"),
            ("lower_flange_thickness_mm", "thickness_mm"),
            ("horizontal_bridge_thickness_mm", "thickness_mm"),
            ("total_depth_mm", "thickness_mm"),
            ("depth_mm", "thickness_mm"),
            ("total_length", "total_length"),
            ("rim_width", "rim_width"),
            ("outer_d", "outer_d"),
            ("outer_tip_d", "outer_d"),
            ("major_d", "outer_d"),
            ("bore_d", "bore_d"),
            ("face_width_mm", "thickness_mm"),
            ("tooth_count_z", "tooth_count"),
            ("horizontal_width_mm", "horizontal_width_mm"),
            ("perpendicular_thickness_mm", "perpendicular_thickness_mm"),
            ("overall_bounding_height_mm", "overall_bounding_height_mm"),
            ("left_height_mm", "left_height_mm"),
        ):
            val = geom.get(key_src)
            if isinstance(val, (int, float)) and key_dst not in dims:
                dims[key_dst] = float(val)

        # Detect bent sheet-metal parts so 3D bounding-box depth is not mistaken for solid plate thickness
        bends = geom.get("bends")
        if isinstance(bends, list) and len(bends) > 0:
            dims["has_bends"] = 1.0

        # Parallelogram / slanted bar special mappings (e.g., 42215 & 42212/01)
        if "perpendicular_thickness_mm" in dims and "thickness_mm" not in dims:
            dims["thickness_mm"] = dims["perpendicular_thickness_mm"]
        if "overall_bounding_height_mm" in dims and "width_mm" not in dims:
            dims["width_mm"] = dims["overall_bounding_height_mm"]
        elif "horizontal_width_mm" in dims and "width_mm" not in dims:
            dims["width_mm"] = dims["horizontal_width_mm"]
        if "left_height_mm" in dims and "width_mm" not in dims:
            dims["width_mm"] = dims["left_height_mm"]

        # Geometry-level overall_dims / overall_dims_mm / block_dims_mm
        for ov_key in ("overall_dims_mm", "overall_dims", "block_dims_mm"):
            if geom.get(ov_key) is not None:
                _ingest_overall_dims_object(geom.get(ov_key), dims, part_type)

    # Top-level overall_dims_mm fills any still-missing dimensions (e.g., 42202-03, 42202-02, 42236-01)
    if top_overall is not None:
        _ingest_overall_dims_object(top_overall, dims, part_type)

    if "width_mm" not in dims and "height_mm" in dims:
        dims["width_mm"] = dims["height_mm"]

    if not isinstance(geom, dict):
        return dims, features, tols

    # Tube / channel section geometry
    section = geom.get("section")
    if isinstance(section, dict):
        w_sec = section.get("width_mm") or section.get("flange_width_b_mm")
        h_sec = section.get("height_mm") or section.get("height_h_mm")
        t_sec = section.get("wall_thickness_mm") or section.get("web_thickness_d_mm")
        if isinstance(w_sec, (int, float)):
            dims.setdefault("width_mm", float(w_sec))
        if isinstance(h_sec, (int, float)):
            dims.setdefault("height_mm", float(h_sec))
        if isinstance(t_sec, (int, float)):
            dims.setdefault("thickness_mm", float(t_sec))
        if section.get("profile_spec") or geom.get("section_spec"):
            features.append(f"型材截面 {section.get('profile_spec') or geom.get('section_spec')}")

    # Bore dict (e.g., 42206/01, 42231, 42235)
    bore = geom.get("bore")
    if isinstance(bore, dict):
        bd = bore.get("diameter") or bore.get("d")
        if isinstance(bd, (int, float)) and bd > 0:
            dims.setdefault("bore_d", float(bd))
        if bore.get("tol") and bd:
            tols.append(f"Ø{bd}{bore['tol']}")

    # Flange dict (e.g., 42235)
    flange = geom.get("flange")
    if isinstance(flange, dict) and isinstance(flange.get("outer_d"), (int, float)):
        dims.setdefault("outer_d", float(flange["outer_d"]))

    # Extract max diameter & bore from shaft revolve steps/segments/profile
    max_d = dims.get("outer_d", 0.0)
    for seg_key in ("steps", "segments"):
        segs = geom.get(seg_key)
        if isinstance(segs, list):
            for s in segs:
                if not isinstance(s, dict):
                    continue
                for dk in ("d", "outer_d", "diameter", "diameter_mm", "major_d"):
                    dv = s.get(dk)
                    if isinstance(dv, (int, float)) and dv > max_d:
                        max_d = float(dv)
                if isinstance(s.get("bore_d"), (int, float)) and s["bore_d"] > 0:
                    dims.setdefault("bore_d", float(s["bore_d"]))
                if isinstance(s.get("post_weld_bore_d"), (int, float)) and s["post_weld_bore_d"] > 0:
                    dims.setdefault("post_weld_bore_d", float(s["post_weld_bore_d"]))
                if s.get("tol"):
                    tols.append(str(s["tol"]))
    prof = geom.get("revolve_profile_mm")
    if isinstance(prof, list):
        for pt in prof:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2 and isinstance(pt[1], (int, float)):
                max_d = max(max_d, abs(float(pt[1])) * 2.0)
    if max_d > 0 and "outer_d" not in dims:
        dims["outer_d"] = round(max_d, 2)

    # Pulley grooves
    grooves = geom.get("grooves")
    if isinstance(grooves, dict) and grooves.get("count"):
        g_cnt = int(grooves["count"])
        dims["groove_count"] = float(g_cnt)
        belt = grooves.get("belt_type", "V")
        angle = grooves.get("angle_deg", 34)
        features.append(f"{g_cnt}槽{belt}型带槽({angle}°)")
        if grooves.get("angle_tol"):
            tols.append(f"槽角{grooves['angle_tol']}")
    elif isinstance(grooves, list) and grooves:
        dims["groove_count"] = float(len(grooves))
        features.append(f"{len(grooves)}处退刀槽/环槽")

    # Keyways
    keyways = geom.get("keyways")
    if isinstance(keyways, list) and keyways:
        dims["keyway_count"] = float(len(keyways))
        kw_labels = []
        for kw in keyways:
            if isinstance(kw, dict):
                w = kw.get("width") or kw.get("width_mm")
                wt = kw.get("width_tol", "")
                if w is not None:
                    kw_labels.append(f"键槽{w}{wt}")
                    if wt:
                        tols.append(f"键槽{w}{wt}")
        features.append("、".join(kw_labels) if kw_labels else f"{len(keyways)}处键槽")

    # Threads (distinguish pre-weld vs post-weld deferred)
    threads = geom.get("threads")
    if isinstance(threads, list) and threads:
        dims["thread_count"] = float(len(threads))
        deferred_t = sum(1 for t in threads if isinstance(t, dict) and _is_entry_post_weld(t))
        dims["deferred_thread_count"] = float(deferred_t)
        specs = [
            str(t.get("spec") or t.get("designation") or t.get("thread_spec") or "螺纹")
            for t in threads
            if isinstance(t, dict)
        ]
        features.append("螺纹:" + "/".join(dict.fromkeys(specs[:3])))

    # Holes & cutouts (distinguish pre-weld vs post-weld deferred, track min hole_d)
    holes = geom.get("holes")
    if isinstance(holes, list) and holes:
        dims["hole_count"] = float(len(holes))
        deferred_h = sum(1 for h in holes if isinstance(h, dict) and _is_entry_post_weld(h))
        dims["deferred_hole_count"] = float(deferred_h)
        tapped_cnt = sum(
            1
            for h in holes
            if isinstance(h, dict)
            and (
                "tap" in str(h.get("type", "")).lower()
                or "thread" in str(h.get("type", "")).lower()
                or h.get("thread_spec")
                or (str(h.get("spec", "")).upper().startswith("M"))
            )
            and not _is_entry_post_weld(h)
        )
        if tapped_cnt > 0:
            dims["tapped_hole_count"] = float(tapped_cnt)
        hole_ds = [
            float(h.get("d") or h.get("through_d") or 0.0)
            for h in holes
            if isinstance(h, dict) and (h.get("d") or h.get("through_d"))
        ]
        if hole_ds:
            dims["min_hole_d"] = min(hole_ds)
        has_cbore = any(
            isinstance(h, dict)
            and (h.get("cbore_d") or h.get("csk_d") or "counter" in str(h.get("type", "")).lower())
            for h in holes
        )
        if has_cbore:
            dims["has_counterbore"] = 1.0
        labels = [str(h.get("count_label")) for h in holes if isinstance(h, dict) and h.get("count_label")]
        if labels:
            features.extend(list(dict.fromkeys(labels))[:3])
        else:
            features.append(f"{len(holes)}处孔系")
        for h in holes:
            if isinstance(h, dict) and h.get("tol"):
                tols.append(f"Ø{h.get('d', '')}{h['tol']}")

    cutouts = geom.get("cutouts")
    if isinstance(cutouts, list) and cutouts:
        dims["cutout_count"] = float(len(cutouts))
        features.append(f"{len(cutouts)}处切口/长槽")

    # Stepped half bore (42229 / 42230)
    half_bore = geom.get("stepped_half_bore")
    if isinstance(half_bore, dict):
        segs = half_bore.get("segments", [])
        for seg in segs:
            if isinstance(seg, dict) and seg.get("tol"):
                tols.append(f"Ø{seg.get('d')}{seg['tol']}")
                features.append(f"合装阶梯轴承孔Ø{seg.get('d')}{seg['tol']}")

    if geom.get("bore_tol") and geom.get("bore_d"):
        tols.append(f"Ø{geom['bore_d']}{geom['bore_tol']}")
    if geom.get("width_tol") and geom.get("width_mm"):
        tols.append(f"宽{geom['width_mm']}{geom['width_tol']}")

    gdt = geom.get("gdt")
    if isinstance(gdt, list):
        for g in gdt:
            if isinstance(g, dict):
                val = g.get("value_mm") or g.get("tol")
                if val:
                    tols.append(f"{g.get('type', '形位公差')}{val}")

    if part_type == "gear" and dims.get("tooth_count"):
        features.insert(0, f"{int(dims['tooth_count'])}齿(Ø{dims.get('outer_d', 0):.0f})")

    return dims, features, tols


def _extract_bp2sw_spec(data: Dict[str, Any]) -> Tuple[str, Dict[str, float], List[str], List[str]]:
    cat = str(data.get("category", ""))
    dims: Dict[str, float] = {}
    features: List[str] = []
    tols: List[str] = []

    if cat == "plate_with_holes" and isinstance(data.get("plate"), dict):
        pl = data["plate"]
        dims["length_mm"] = float(pl.get("length_mm", 0))
        dims["width_mm"] = float(pl.get("width_mm", 0))
        dims["thickness_mm"] = float(pl.get("thickness_mm", 0))
        holes = pl.get("holes") or []
        slots = pl.get("slots") or []
        dims["hole_count"] = float(len(holes))
        dims["cutout_count"] = float(len(slots))
        features.append(f"平板{dims['length_mm']:.0f}×{dims['width_mm']:.0f}×t{dims['thickness_mm']:.0f}")
        if holes:
            features.append(f"{len(holes)}×孔")
        if slots:
            features.append(f"{len(slots)}×腰形槽")
        return "plate", dims, features, tols

    if cat == "v_pulley" and isinstance(data.get("v_pulley"), dict):
        vp = data["v_pulley"]
        dims["outer_d"] = float(vp.get("outer_diameter_mm", 0))
        dims["total_length"] = float(vp.get("total_width_mm", 0))
        dims["bore_d"] = float(vp.get("bore_diameter_mm", 0))
        dims["groove_count"] = float(vp.get("groove_count", 1))
        if vp.get("keyway_width_mm", 0) > 0:
            dims["keyway_count"] = 1.0
        features.append(f"{int(dims['groove_count'])}槽V带轮 Ø{dims['outer_d']:.0f}")
        if vp.get("bore_tolerance"):
            tols.append(f"Ø{dims['bore_d']:.0f}{vp['bore_tolerance']}")
        return "pulley", dims, features, tols

    if cat == "shaft_or_bolt" and isinstance(data.get("shaft_or_bolt"), dict):
        sb = data["shaft_or_bolt"]
        dims["total_length"] = float(sb.get("total_length_mm", 0))
        steps = sb.get("steps") or []
        max_d = max((float(s.get("diameter_mm", 0)) for s in steps if isinstance(s, dict)), default=0.0)
        dims["outer_d"] = max_d
        t_cnt = sum(1 for s in steps if isinstance(s, dict) and s.get("is_threaded"))
        if t_cnt:
            dims["thread_count"] = float(t_cnt)
            features.append(f"{t_cnt}段螺纹")
        for s in steps:
            if isinstance(s, dict) and s.get("tolerance"):
                tols.append(f"Ø{s.get('diameter_mm')}{s['tolerance']}")
        features.append(f"阶梯轴 Ø{max_d:.0f}×{dims['total_length']:.0f}")
        return "shaft_revolve", dims, features, tols

    if cat == "bushing_or_flange" and isinstance(data.get("bushing_or_flange"), dict):
        bf = data["bushing_or_flange"]
        dims["outer_d"] = float(bf.get("outer_diameter_mm", 0))
        dims["bore_d"] = float(bf.get("bore_diameter_mm", 0))
        dims["total_length"] = float(bf.get("total_length_mm", 0))
        dims["hole_count"] = float(bf.get("bolt_hole_count", 0))
        features.append(f"法兰/套筒 Ø{dims['outer_d']:.0f}×{dims['total_length']:.0f}")
        return "shaft_revolve", dims, features, tols

    if cat == "profile_tube" and isinstance(data.get("profile_tube"), dict):
        pt = data["profile_tube"]
        dims["width_mm"] = float(pt.get("width_mm", 0))
        dims["height_mm"] = float(pt.get("height_mm", 0))
        dims["thickness_mm"] = float(pt.get("wall_thickness_mm", 0))
        dims["length_mm"] = float(pt.get("length_mm", 0))
        holes = pt.get("holes") or []
        dims["hole_count"] = float(len(holes))
        features.append(
            f"型材管 {dims['width_mm']:.0f}×{dims['height_mm']:.0f}×{dims['thickness_mm']:.1f} L={dims['length_mm']:.0f}"
        )
        return "tube", dims, features, tols

    return "plate", dims, features, tols


def merge_json_specs(
    parts: List[PartItem],
    specs_dir: str | Path,
    blueprints_dir: Optional[str | Path] = None,
) -> List[PartItem]:
    """Merge verified Z25-20 or bp2sw JSON blueprint specs into PartItem objects."""
    sdir = Path(specs_dir)
    if not sdir.exists():
        raise FileNotFoundError(f"图纸规格目录不存在: {sdir}")
    bdir = Path(blueprints_dir) if blueprints_dir is not None else None

    by_dno: Dict[str, PartItem] = {p.drawing_no: p for p in parts}
    by_safe: Dict[str, PartItem] = {p.safe_id: p for p in parts}

    for json_path in sorted(sdir.glob("*.json")):
        fname = json_path.name.lower()
        if fname == "progress_state.json" or "purchased" in fname:
            continue

        try:
            raw_text = json_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"解析规格 JSON 失败 ({json_path.name}): {exc}") from exc
        if not isinstance(data, dict):
            continue

        is_bp2sw = "drawing_number" in data and "drawing_no" not in data
        dno = _normalize_drawing_no(
            data.get("drawing_number") if is_bp2sw else data.get("drawing_no")
        )
        if not dno:
            continue

        target = by_dno.get(dno) or by_safe.get(_safe_id(dno))
        if target is None:
            continue

        target.has_json_spec = True
        target.raw_spec_path = str(json_path)

        explicit_ht: Optional[str] = None
        explicit_sf: Optional[str] = None

        if is_bp2sw:
            part_type, dims, features, tols = _extract_bp2sw_spec(data)
            target.part_type = part_type
            if data.get("blueprint_weight_kg") is not None:
                target.verified_weight_kg = float(data["blueprint_weight_kg"])
            if data.get("default_roughness"):
                target.roughness = str(data["default_roughness"])
            notes = [str(n) for n in (data.get("technical_notes") or [])]
            ht_raw = str(data.get("heat_treatment") or "")
            combined_text = " | ".join([ht_raw, *notes, target.orig_remarks])
            target.tech_notes = notes
            target.geometry_dims = dims
            target.blank_hint = str(data.get("blank_hint") or "").strip()
            has_pw, pw_notes = _detect_post_weld_deferred(
                data, {}, notes, target.blank_hint, target.is_weldment_parent
            )
            target.has_post_weld_deferred_features = has_pw
            target.post_weld_deferred_notes = pw_notes
        else:
            raw_pt = str(data.get("part_type") or target.part_type or "plate")
            part_type = _normalize_part_type(
                raw_pt,
                target.drawing_no,
                target.name,
                target.category,
                target.material,
                target.is_weldment_parent,
                target.orig_process_type,
            )
            target.part_type = part_type
            if data.get("module"):
                target.module = str(data["module"])
            if data.get("estimated_weight_kg") is not None:
                target.verified_weight_kg = float(data["estimated_weight_kg"])
            if data.get("roughness_default"):
                target.roughness = str(data["roughness_default"])

            geom = data.get("geometry") or {}
            dims, features, tols = _extract_z25_geometry_dims(
                part_type,
                geom,
                top_overall=data.get("overall_dims_mm"),
            )
            target.geometry_dims = dims

            bh = data.get("blank_hint") or (
                geom.get("blank_recommendation_mm") if isinstance(geom, dict) else None
            )
            target.blank_hint = str(bh).strip() if bh else ""

            notes = [str(n) for n in (data.get("tech_notes") or [])]
            drawing_dims = [str(n) for n in (data.get("drawing_dims") or [])]
            target.tech_notes = notes
            target.verification_notes = str(data.get("verification_notes") or "").strip()
            json_text = " | ".join([*notes, *drawing_dims])
            combined_text = " | ".join([*notes, *drawing_dims, target.orig_remarks])

            if data.get("heat_treatment") is not None and str(data.get("heat_treatment")).strip():
                explicit_ht = str(data["heat_treatment"]).strip()
                target.explicit_heat_treat_in_json = True
            raw_sf_field = (
                data.get("surface_treatment")
                if data.get("surface_treatment") is not None
                else data.get("surface_finish")
            )
            if raw_sf_field is not None and str(raw_sf_field).strip():
                explicit_sf = str(raw_sf_field).strip()
                target.explicit_surface_treat_in_json = True

            has_pw, pw_notes = _detect_post_weld_deferred(
                data, geom, notes, target.blank_hint, target.is_weldment_parent
            )
            target.has_post_weld_deferred_features = has_pw
            target.post_weld_deferred_notes = pw_notes

        # Subtype detection (washer_disc / bushing_ring / crank_disc)
        target.part_subtype = _detect_part_subtype(
            target.part_type, target.name, target.geometry_dims
        )

        # Heat treatment: authoritative JSON (explicit field -> JSON notes) overrides BOM remarks
        ht_source_text = combined_text if is_bp2sw else (json_text if json_text.strip() else combined_text)
        ht = _extract_heat_treatment(
            ht_source_text,
            explicit_field=explicit_ht,
            is_weldment=target.is_weldment_parent,
        )
        if explicit_ht is not None or (not is_bp2sw and json_text.strip()):
            target.heat_treatment = ht
        elif ht:
            target.heat_treatment = ht
        elif target.is_weldment_parent:
            target.heat_treatment = ht

        # Surface finish: authoritative JSON (explicit field -> JSON notes) overrides BOM remarks
        sf = _extract_surface_finish(
            ht_source_text,
            explicit_field=explicit_sf,
            is_weldment=target.is_weldment_parent,
            drawing_no=target.drawing_no,
        )
        if explicit_sf is not None or (not is_bp2sw and json_text.strip()):
            target.surface_finish = sf
        elif sf:
            target.surface_finish = sf
        elif not target.is_weldment_parent:
            if any(neg in combined_text for neg in ("未注发蓝", "未注热处理与发蓝", "未注表面处理")):
                target.surface_finish = ""

        note_tols = _TOL_PATTERN.findall(combined_text)
        merged_tols = list(dict.fromkeys([*tols, *note_tols]))
        if merged_tols:
            target.tolerances = "；".join(merged_tols[:6])

        if features:
            target.features_summary = "；".join(dict.fromkeys(features))

        target.upright_image = _resolve_upright_image(
            data.get("upright_image"),
            target.safe_id,
            target.drawing_no,
            bdir,
        )

    # Also attach upright blueprint preview PNGs for parts without JSON specs
    if bdir is not None and bdir.exists():
        for part in parts:
            if not part.upright_image:
                part.upright_image = _resolve_upright_image(
                    None, part.safe_id, part.drawing_no, bdir
                )

    return parts


def default_z25_purchased_items() -> List[PurchasedItem]:
    """Realistic editable baseline purchased & standard parts list for Z25-20 step feeder."""
    items = [
        PurchasedItem(
            code="PUR-001",
            name="三相异步电动机",
            spec="Y100L2-4 / YE3-100L2-4 3.0kW 1440r/min B3",
            category="动力驱动",
            qty=1,
            unit_price_rmb=1180.0,
            lead_days=5.0,
            supplier_note="默认估算清单（可按42001装配明细表编辑）",
        ),
        PurchasedItem(
            code="PUR-002",
            name="摆线针轮/蜗轮减速机",
            spec="BWD1-23-3kW 或 WPDS100 i=25",
            category="动力驱动",
            qty=1,
            unit_price_rmb=2450.0,
            lead_days=7.0,
            supplier_note="默认估算清单（主机核心外购传动件）",
        ),
        PurchasedItem(
            code="PUR-003",
            name="B型三角V带",
            spec="GB/T 11544 B型 双根配组",
            category="传动件",
            qty=4,
            unit_price_rmb=38.0,
            lead_days=2.0,
            supplier_note="配皮带轮 42021~42024",
        ),
        PurchasedItem(
            code="PUR-004",
            name="深沟球轴承(主轴/曲盘)",
            spec="GB/T 276 6208-2RS (Ø40×Ø80×18)",
            category="标准轴承",
            qty=4,
            unit_price_rmb=46.0,
            lead_days=3.0,
            supplier_note="配剖分轴承座 42229/42230 Ø80J7",
        ),
        PurchasedItem(
            code="PUR-005",
            name="深沟球轴承(辅助轴)",
            spec="GB/T 276 6205-2RS / 6206-2RS",
            category="标准轴承",
            qty=6,
            unit_price_rmb=28.0,
            lead_days=3.0,
            supplier_note="配传动轴与接手支座",
        ),
        PurchasedItem(
            code="PUR-006",
            name="传动链条与张紧件",
            spec="GB/T 1243 12A/16A 滚子链条及接头",
            category="传动件",
            qty=2,
            unit_price_rmb=185.0,
            lead_days=3.0,
            supplier_note="料斗星轮传动副",
        ),
        PurchasedItem(
            code="PUR-007",
            name="电气控制箱与行程限位",
            spec="含变频/接触器、急停按钮、接近开关、线槽电缆",
            category="电气控制",
            qty=1,
            unit_price_rmb=1850.0,
            lead_days=6.0,
            supplier_note="默认估算清单（按需选配变频控制）",
        ),
        PurchasedItem(
            code="PUR-008",
            name="GB/T 标准紧固件套包",
            spec="8.8级螺栓/螺母/平弹垫 M5~M20、圆柱销、平键",
            category="标准紧固件",
            qty=1,
            unit_price_rmb=420.0,
            lead_days=2.0,
            supplier_note="整机装配用标准件套包",
        ),
        PurchasedItem(
            code="PUR-009",
            name="密封圈与润滑油杯组件",
            spec="骨架油封、O形圈、M8油杯、工业润滑脂",
            category="标准密封件",
            qty=1,
            unit_price_rmb=160.0,
            lead_days=2.0,
            supplier_note="轴承座与导轨润滑密封",
        ),
        PurchasedItem(
            code="PUR-010",
            name="工业防锈底漆与面漆辅料",
            spec="环氧富锌底漆 + 工业灰/蓝面漆 + 稀释剂",
            category="涂装辅料",
            qty=1,
            unit_price_rmb=380.0,
            lead_days=2.0,
            supplier_note="整机框架与防护件涂装",
        ),
    ]
    for item in items:
        item.recompute_total()
    return items


def _estimate_purchased_component_price_and_lead(entry: Dict[str, Any]) -> Tuple[float, float]:
    cat = str(entry.get("category") or "")
    desig = str(entry.get("designation") or "").upper()
    name = str(entry.get("name_cn") or "")
    combined = f"{cat} {desig} {name}"

    if "微型" in combined or "90YS" in desig or "60W" in combined:
        return 380.0, 5.0
    if "电机" in cat or "电动机" in name or "Y100" in desig:
        kw = float(entry.get("power_kw") or 3.0)
        return round(max(450.0, kw * 390.0), 2), 5.0
    if "减速" in combined or "WJ" in desig:
        cd = float(entry.get("center_distance_mm") or 110.0)
        return round(max(1200.0, cd * 26.0), 2), 7.0
    if "杆端" in combined or "JF24" in desig:
        return (72.0 if ("LH" in desig or "左" in combined) else 68.0), 3.0
    if "调心" in combined or "2208" in desig:
        return 65.0, 3.0
    if "薄壁" in combined or "61901" in desig or "901" in desig:
        return 18.0, 3.0
    if "轴承" in combined:
        return 32.0, 3.0
    if "圆带" in combined or "橡胶" in combined:
        return 28.0, 2.0
    if "带" in combined:
        return 35.0, 2.0
    return 150.0, 4.0


def _estimate_std_fastener_unit_price(std_code: str, spec: str, name_cn: str) -> float:
    code = std_code.upper()
    sp = spec.upper()
    m_dia = re.search(r"M(\d+)", sp)
    dia = int(m_dia.group(1)) if m_dia else 10

    if code.startswith("J43"):
        return 15.0
    if code.startswith("J64"):
        return 12.0
    if code.startswith("J44"):
        return 8.5
    if code.startswith("J31"):
        return 2.5
    if code.startswith(("J51", "J54")):
        num_m = _NUM_RE.search(sp)
        w_dia = int(float(num_m.group(0))) if num_m else 10
        if w_dia >= 20:
            return 1.2
        if w_dia >= 12:
            return 0.45
        return 0.25
    if code.startswith("J11"):
        if dia >= 24:
            return 6.5 if "LH" not in sp else 9.5
        if dia >= 16:
            return 3.2
        if dia >= 12:
            return 1.2
        return 0.5
    if code.startswith(("J21", "J22", "J29")):
        if dia >= 20:
            return 6.0
        if dia >= 12:
            return 2.4
        if dia >= 10:
            return 1.6
        if dia >= 8:
            return 0.9
        return 0.45
    return 2.0


def _parse_lead_days(entry: Dict[str, Any], default_days: float) -> float:
    raw = entry.get("lead_days")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default_days
    return max(0.0, float(raw))


def load_purchased_bom(specs_dir_or_json: Optional[str | Path] = None) -> List[PurchasedItem]:
    """Load purchased/standard BOM from JSON file or directory, with Z25-20 default fallback."""
    target_json: Optional[Path] = None
    if specs_dir_or_json is not None:
        p = Path(specs_dir_or_json)
        if p.is_file():
            target_json = p
        elif p.is_dir():
            cand = p / "42001_purchased_and_std_bom.json"
            if cand.exists():
                target_json = cand

    if target_json is None:
        return default_z25_purchased_items()

    try:
        payload = json.loads(target_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"读取外购件 JSON 失败 ({target_json}): {exc}") from exc

    if isinstance(payload, dict) and (
        "purchased_components" in payload or "standard_parts_consolidated" in payload
    ):
        items: List[PurchasedItem] = []

        for idx, pc in enumerate(payload.get("purchased_components") or [], start=1):
            if not isinstance(pc, dict):
                continue
            ref_price, ref_lead = _estimate_purchased_component_price_and_lead(pc)
            has_explicit_price = pc.get("unit_price_rmb") is not None
            unit_price = max(0.0, float(pc["unit_price_rmb"])) if has_explicit_price else ref_price
            lead_days = _parse_lead_days(pc, ref_lead)

            desig = str(pc.get("designation") or "").strip()
            raw_spec = str(pc.get("spec_raw_on_drawing") or "").strip()
            spec = desig if desig else raw_spec
            if desig and raw_spec and desig not in raw_spec:
                spec = f"{desig} ({raw_spec})"

            note_parts: List[str] = []
            if not has_explicit_price:
                note_parts.append("参考估算单价，可编辑")
            if pc.get("notes"):
                note_parts.append(str(pc["notes"]).strip()[:120])

            item = PurchasedItem(
                code=str(pc.get("item_id") or f"P{idx:02d}"),
                name=str(pc.get("name_cn") or pc.get("name") or "外购件"),
                spec=spec,
                category=str(pc.get("category") or "外购件"),
                qty=max(1, int(pc.get("qty") or 1)),
                unit_price_rmb=unit_price,
                lead_days=lead_days,
                supplier_note=" | ".join(note_parts),
            )
            item.recompute_total()
            items.append(item)

        for idx, sp in enumerate(payload.get("standard_parts_consolidated") or [], start=1):
            if not isinstance(sp, dict):
                continue
            std_code = str(sp.get("std_code") or f"STD-{idx:02d}")
            name_cn = str(sp.get("name_cn") or "标准件")
            gb_equiv = str(sp.get("gb_equiv") or "").strip()
            spec_raw = str(sp.get("spec") or "").strip()
            full_spec = f"{gb_equiv} {spec_raw}".strip() if gb_equiv else spec_raw

            has_explicit_price = sp.get("unit_price_rmb") is not None
            unit_price = (
                max(0.0, float(sp["unit_price_rmb"]))
                if has_explicit_price
                else _estimate_std_fastener_unit_price(std_code, spec_raw, name_cn)
            )
            lead_days = _parse_lead_days(sp, 2.0)

            used_on = sp.get("used_on")
            used_str = (
                f"用于: {', '.join(str(u) for u in used_on[:3])}"
                if isinstance(used_on, list) and used_on
                else ""
            )
            note_parts = ["参考估算单价，可编辑"] if not has_explicit_price else []
            if used_str:
                note_parts.append(used_str)

            item = PurchasedItem(
                code=f"{std_code}-{idx:02d}",
                name=name_cn,
                spec=full_spec,
                category="标准紧固件",
                qty=max(1, int(sp.get("total_qty") or sp.get("qty") or 1)),
                unit_price_rmb=unit_price,
                lead_days=lead_days,
                supplier_note=" | ".join(note_parts),
            )
            item.recompute_total()
            items.append(item)

        return items

    if isinstance(payload, dict):
        if "items" in payload:
            raw_items = payload["items"]
        elif "purchased_items" in payload:
            raw_items = payload["purchased_items"]
        else:
            raise ValueError(
                f"外购件 JSON 顶层结构未识别 ({target_json.name})，顶层键为: {list(payload.keys())}"
            )
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ValueError(f"外购件 JSON 格式无效 ({target_json.name}): 期望 list 或 dict")

    if not isinstance(raw_items, list):
        raise ValueError(f"外购件 JSON 条目列表无效 ({target_json.name})")

    items = []
    for idx, entry in enumerate(raw_items, start=1):
        if not isinstance(entry, dict):
            continue
        item = PurchasedItem(
            code=str(entry.get("code") or f"PUR-{idx:03d}"),
            name=str(entry.get("name") or "未命名外购件"),
            spec=str(entry.get("spec") or ""),
            category=str(entry.get("category") or "外购件"),
            qty=max(1, int(entry.get("qty") or 1)),
            unit_price_rmb=max(0.0, float(entry.get("unit_price_rmb") or 0.0)),
            total_price_rmb=float(entry.get("total_price_rmb") or 0.0),
            lead_days=_parse_lead_days(entry, 3.0),
            supplier_note=str(entry.get("supplier_note") or ""),
        )
        item.recompute_total()
        items.append(item)
    return items


def _estimate_missing_machining_impact(part: PartItem) -> float:
    """Conservative ¥40/h baseline estimate for missing Sheet2 machining/welding cost."""
    wt = part.effective_weight_kg
    if part.is_weldment_parent:
        est_hours = max(12.0, min(120.0, wt * 0.16))
    else:
        est_hours = max(4.0, min(40.0, wt * 0.16))
    return round(est_hours * 40.0, 2)


def audit_bom(
    parts: List[PartItem],
    xlsx_path: Optional[str | Path] = None,
) -> List[AuditFinding]:
    """Run deterministic original-table validation checks and quantify financial impacts."""
    findings: List[AuditFinding] = []
    by_dno = {p.drawing_no: p for p in parts}

    for p in parts:
        # 1. Multi-qty material formula undercount (=J{r}*F{r} instead of =J{r}*F{r}*E{r})
        if not p.is_weldment_parent and p.qty > 1 and p.nominal_weight_kg > 0:
            unit_price = p.orig_unit_mat_price or 6.0
            single_mat = round(p.nominal_weight_kg * unit_price, 2)
            full_mat = round(single_mat * p.qty, 2)
            formula_missing_qty = bool(
                p.orig_formula_i
                and "*F" in p.orig_formula_i.upper()
                and "*E" not in p.orig_formula_i.upper()
            )
            value_matches_single = (
                p.orig_mat_cost is not None
                and abs(p.orig_mat_cost - single_mat) <= max(0.25, single_mat * 0.03)
                and p.orig_mat_cost < full_mat - 0.1
            )
            if formula_missing_qty or value_matches_single:
                shortfall = round((p.qty - 1) * p.nominal_weight_kg * unit_price, 2)
                findings.append(
                    AuditFinding(
                        severity="CRITICAL" if shortfall >= 50.0 else "WARNING",
                        drawing_no=p.drawing_no,
                        category="多件数材料费漏乘",
                        description=(
                            f"件数={p.qty}，原表材料费公式({p.orig_formula_i or '按单件计算'})仅计1件材料费"
                            f" ¥{single_mat:.2f}，漏计 {p.qty - 1} 件材料费 ¥{shortfall:.2f}。"
                        ),
                        financial_impact_rmb=shortfall,
                    )
                )

        # 2. Missing machining / hours blanks (missing in Sheet2 or blank K/H/L)
        if p.missing_in_sheet2 or p.orig_hours is None or p.orig_mach_cost is None or p.orig_total_cost is None:
            est_impact = _estimate_missing_machining_impact(p)
            findings.append(
                AuditFinding(
                    severity="CRITICAL",
                    drawing_no=p.drawing_no,
                    category="漏项缺失加工费",
                    description=(
                        f"{p.name}（{p.effective_weight_kg:.1f}kg）在 Sheet2 中缺失或工时/加工费/总成本为空，"
                        f"导致 VLOOKUP 漏算加工成本（按工厂平价基准保守漏计约 ¥{est_impact:.2f}）。"
                    ),
                    financial_impact_rmb=est_impact,
                )
            )

        # 3. Weldment parent + child steel double-counting
        if p.is_weldment_parent:
            overcharged = 0.0
            reasons: List[str] = []
            if p.orig_mat_cost is not None and p.orig_mat_cost > 0.01:
                overcharged = max(overcharged, float(p.orig_mat_cost))
                reasons.append(f"Sheet1 材料费列计入 ¥{p.orig_mat_cost:.2f}")
            if (
                p.orig_total_cost is not None
                and p.orig_mach_cost is not None
                and (p.orig_total_cost - p.orig_mach_cost * p.qty) > 0.5
            ):
                extra = round(p.orig_total_cost - p.orig_mach_cost * p.qty, 2)
                if extra > overcharged:
                    overcharged = extra
                reasons.append(
                    f"原表总成本 ¥{p.orig_total_cost:.2f} 超出加工费×件数 ¥{p.orig_mach_cost * p.qty:.2f} 达 ¥{extra:.2f}"
                )
            elif p.sheet2_mat_cost is not None and p.sheet2_mat_cost > 0.01 and overcharged == 0.0:
                overcharged = float(p.sheet2_mat_cost)
                reasons.append(f"Sheet2 材料费列计入 ¥{p.sheet2_mat_cost:.2f}")

            if overcharged > 0.01:
                findings.append(
                    AuditFinding(
                        severity="CRITICAL",
                        drawing_no=p.drawing_no,
                        category="焊接件材料重复计价",
                        description=(
                            f"焊接父件 {p.name} 的子件钢材已在明细表中单独计费，但父件行重复计入原材料费"
                            f" ¥{overcharged:.2f}（{'；'.join(reasons)}）。"
                        ),
                        financial_impact_rmb=round(-overcharged, 2),
                    )
                )

        # 4. Formula errors, zero weight, drawing number typo, malformed text hours
        if p.typo_normalized_from:
            findings.append(
                AuditFinding(
                    severity="WARNING",
                    drawing_no=p.drawing_no,
                    category="公式与数据异常",
                    description=(
                        f"Sheet1 第{p.excel_row}行原图号笔误为 '{p.typo_normalized_from}'（位于相邻件之间），"
                        f"导致原表 VLOOKUP 错拉方钢管工艺备注；已自动修正为 '{p.drawing_no}' 并交叉校验 Sheet2。"
                    ),
                    financial_impact_rmb=0.0,
                )
            )

        if p.nominal_weight_kg <= 0.0:
            findings.append(
                AuditFinding(
                    severity="CRITICAL",
                    drawing_no=p.drawing_no,
                    category="公式与数据异常",
                    description=(
                        f"Sheet1 第{p.excel_row}行净重为 0 kg（Sheet2 为 {p.sheet2_weight_kg or 0:.2f} kg），"
                        f"导致单价公式 {p.orig_formula_j or '=IFERROR(I/G,\"\")'} 除零失效。"
                    ),
                    financial_impact_rmb=0.0,
                )
            )

        if p.orig_hours_raw:
            over_mach = 0.0
            extra_note = ""
            if (
                p.qty > 1
                and p.orig_hours is not None
                and p.orig_mach_cost is not None
                and abs(p.orig_mach_cost - p.orig_hours * 40.0 * p.qty) < 1.0
                and p.orig_total_cost is not None
                and p.orig_total_cost > p.orig_mach_cost * 1.5
            ):
                over_mach = round(-(p.orig_mach_cost * (p.qty - 1)), 2)
                extra_note = (
                    f"；且 Sheet2 加工费 ¥{p.orig_mach_cost:.2f} 已为 {p.qty} 件合计，"
                    f"Sheet1 再乘件数导致多算加工费 ¥{abs(over_mach):.2f}"
                )
            findings.append(
                AuditFinding(
                    severity="CRITICAL" if over_mach != 0.0 else "WARNING",
                    drawing_no=p.drawing_no,
                    category="公式与数据异常",
                    description=(
                        f"工时列为非数值文本 '{p.orig_hours_raw}'（已解析为 {p.orig_hours} h/件）{extra_note}。"
                    ),
                    financial_impact_rmb=over_mach,
                )
            )

        # 5. Weight deviations > 15% (JSON verified vs original table nominal, and Sheet1 vs Sheet2)
        if p.has_json_spec and p.verified_weight_kg is not None and p.nominal_weight_kg > 0:
            diff_ratio = (p.verified_weight_kg - p.nominal_weight_kg) / p.nominal_weight_kg
            if abs(diff_ratio) > 0.15:
                if p.is_weldment_parent and (p.orig_mat_cost is None or p.orig_mat_cost <= 0.01):
                    mat_delta = 0.0
                    impact_note = "焊接父件在 Sheet1 未计原料费，材料费直接影响 ¥0.00"
                else:
                    unit_price = p.orig_unit_mat_price or 6.0
                    mat_delta = round((p.verified_weight_kg - p.nominal_weight_kg) * p.qty * unit_price, 2)
                    impact_note = f"材料成本影响约 ¥{mat_delta:+.2f}"

                if p.verification_notes:
                    cause = p.verification_notes[:180]
                elif diff_ratio < 0:
                    cause = "原图纸标称重偏高，多为未扣孔/槽/齿形或按毛坯近似估算所致"
                else:
                    cause = "原图纸标称重偏低，多为旧版手算简化扣除体积过大所致"

                findings.append(
                    AuditFinding(
                        severity="WARNING",
                        drawing_no=p.drawing_no,
                        category="重量偏差>15%",
                        description=(
                            f"3D/蓝图核验净重 {p.verified_weight_kg:.3f} kg 与原表标称 {p.nominal_weight_kg:.3f} kg "
                            f"偏差 {diff_ratio * 100:+.1f}%（{impact_note}）。成因说明：{cause}"
                        ),
                        financial_impact_rmb=mat_delta,
                    )
                )

        if (
            p.sheet2_weight_kg is not None
            and p.nominal_weight_kg > 0
            and p.sheet2_weight_kg > 0
        ):
            s2_ratio = (p.sheet2_weight_kg - p.nominal_weight_kg) / p.nominal_weight_kg
            if abs(s2_ratio) > 0.15:
                s1_confirmed_by_3d = (
                    p.has_json_spec
                    and p.verified_weight_kg is not None
                    and abs(p.verified_weight_kg - p.nominal_weight_kg) / p.nominal_weight_kg <= 0.05
                )
                if s1_confirmed_by_3d or (p.is_weldment_parent and (p.orig_mat_cost is None or p.orig_mat_cost <= 0.01)):
                    mat_delta = 0.0
                    cause_s2 = (
                        f"3D蓝图核验质量 {p.verified_weight_kg:.3f} kg 已证实 Sheet1 ({p.nominal_weight_kg:.2f} kg) 准确，"
                        f"系 Sheet2 ({p.sheet2_weight_kg:.2f} kg) 录入小数点/数量级错误，Sheet1 材料计价无额外偏差。"
                        if s1_confirmed_by_3d
                        else "焊接父件在 Sheet1 未计原料费，仅需统一 Sheet1/Sheet2 净重台账。"
                    )
                else:
                    unit_price = p.orig_unit_mat_price or 6.0
                    mat_delta = round((p.sheet2_weight_kg - p.nominal_weight_kg) * p.qty * unit_price, 2)
                    cause_s2 = "Sheet1 与 Sheet2 录入重量存在跨表不一致，需对照图纸核实真实重量。"

                findings.append(
                    AuditFinding(
                        severity="WARNING",
                        drawing_no=p.drawing_no,
                        category="重量偏差>15%",
                        description=(
                            f"Sheet1 标称净重 {p.nominal_weight_kg:.2f} kg 与 Sheet2 重量 {p.sheet2_weight_kg:.2f} kg "
                            f"不一致（偏差 {s2_ratio * 100:+.1f}%）。成因说明：{cause_s2}"
                        ),
                        financial_impact_rmb=mat_delta,
                    )
                )

    # 6. Sub-part per-unit vs machine-total quantity check (42213 qty=2 while 42213/01~05 list 1/2/1/2/2)
    p_42213 = by_dno.get("42213")
    if p_42213 is not None and p_42213.qty > 1:
        child_keys = [f"42213/{i:02d}" for i in range(1, 6)]
        children = [by_dno[k] for k in child_keys if k in by_dno]
        if len(children) == 5:
            actual_qtys = [c.qty for c in children]
            if actual_qtys == [1, 2, 1, 2, 2]:
                scaled_qtys = [q * p_42213.qty for q in actual_qtys]
                findings.append(
                    AuditFinding(
                        severity="WARNING",
                        drawing_no="42213/01~05",
                        category="子件数量口径疑误",
                        description=(
                            f"焊接父件 42213（动滑板）整机数量为 {p_42213.qty} 套，但原表 Sheet1 中子件 "
                            f"42213/01~05 所列数量为单套用量 ({'/'.join(map(str, actual_qtys))})，"
                            f"而非整机总用量 ({'/'.join(map(str, scaled_qtys))})；系统暂按原表数量加载，请人工复审确认。"
                        ),
                        financial_impact_rmb=0.0,
                    )
                )

    # Workbook-level formula & error-cell inspection (circular ref I96=0, #N/A, #REF!)
    if xlsx_path is not None and Path(xlsx_path).exists():
        import openpyxl

        wb_v = openpyxl.load_workbook(xlsx_path, data_only=True)
        wb_f = openpyxl.load_workbook(xlsx_path, data_only=False)
        try:
            if "Sheet1" in wb_f.sheetnames:
                ws_f = wb_f["Sheet1"]
                ws_v = wb_v["Sheet1"]
                circ_rows: List[int] = []
                for r in range(3, min(ws_f.max_row + 1, 200)):
                    fi = str(ws_f.cell(r, 9).value or "").upper()
                    fj = str(ws_f.cell(r, 10).value or "").upper()
                    if f"J{r}" in fi and f"I{r}" in fj:
                        circ_rows.append(r)

                if circ_rows:
                    i96_val = ws_v.cell(96, 9).value
                    i96_frm = str(ws_f.cell(96, 9).value or "")
                    findings.append(
                        AuditFinding(
                            severity="CRITICAL",
                            drawing_no="汇总行(I96)",
                            category="公式与数据异常",
                            description=(
                                f"Sheet1 共 {len(circ_rows)} 个焊接件行(如第{circ_rows[:4]}行)存在 I/J 列循环引用，"
                                f"导致汇总单元格 I96 ({i96_frm}) 缓存结果归零为 {i96_val!r}。"
                            ),
                            financial_impact_rmb=0.0,
                        )
                    )

                err_cells: List[str] = []
                for r in range(1, min(ws_v.max_row + 1, 200)):
                    for c in range(1, min(ws_v.max_column + 1, 30)):
                        val = ws_v.cell(r, c).value
                        if isinstance(val, str) and any(tok in val for tok in _EXCEL_ERROR_TOKENS):
                            coord = ws_v.cell(r, c).coordinate
                            err_cells.append(f"{coord}={val}")
                if err_cells:
                    findings.append(
                        AuditFinding(
                            severity="WARNING",
                            drawing_no="Sheet1杂项列",
                            category="公式与数据异常",
                            description=f"Sheet1 存在 Excel 错误值单元格：{', '.join(err_cells[:10])}。",
                            financial_impact_rmb=0.0,
                        )
                    )
        finally:
            wb_v.close()
            wb_f.close()

    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    findings.sort(key=lambda f: (sev_rank[f.severity], -abs(f.financial_impact_rmb), f.drawing_no))
    return findings


# =============================================================================
# Review Overrides Persistence & Reviewed Excel Round-Trip Import
# =============================================================================
def save_part_reviews(
    path: str | Path,
    reviews: Dict[str, PartReviewOverride],
) -> Path:
    """Persist non-empty PartReviewOverride records to config/part_reviews.json."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        dno: ov.model_dump()
        for dno, ov in sorted(reviews.items())
        if not ov.is_empty_default()
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_part_reviews(
    path: str | Path,
    legacy_overrides_path: Optional[str | Path] = None,
) -> Dict[str, PartReviewOverride]:
    """Load config/part_reviews.json, migrating legacy config/process_overrides.json if needed."""
    target = Path(path)
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"读取复审调参配置失败 ({target.name}): {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"复审调参配置格式无效: {target}")
        return {
            str(dno): PartReviewOverride.model_validate(entry)
            for dno, entry in raw.items()
            if isinstance(entry, dict)
        }

    # Graceful migration from v1.0 process_overrides.json
    if legacy_overrides_path is not None:
        leg = Path(legacy_overrides_path)
        if leg.exists():
            try:
                raw_leg = json.loads(leg.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"迁移旧版工艺覆写配置失败 ({leg.name}): {exc}") from exc
            if isinstance(raw_leg, dict):
                migrated: Dict[str, PartReviewOverride] = {}
                for dno, step_list in raw_leg.items():
                    if isinstance(step_list, list) and step_list:
                        migrated[str(dno)] = PartReviewOverride(
                            review_status="已调整",
                            custom_steps=[ProcessStep.model_validate(s) for s in step_list],
                        )
                return migrated
    return {}


def _strict_nonneg_float(
    val: Any,
    *,
    sheet: str,
    row: int,
    col_name: str,
    allow_blank: bool = True,
) -> Optional[float]:
    if val is None or (isinstance(val, str) and not val.strip()):
        if allow_blank:
            return None
        raise ValueError(f"工作表「{sheet}」第 {row} 行「{col_name}」为空。")
    if isinstance(val, str) and val.strip().startswith("="):
        return None
    parsed = _parse_float(val)
    if parsed is None or not math.isfinite(parsed):
        raise ValueError(f"工作表「{sheet}」第 {row} 行「{col_name}」包含无效数值: {val!r}")
    if parsed < 0.0:
        raise ValueError(f"工作表「{sheet}」第 {row} 行「{col_name}」不能为负数: {parsed}")
    return parsed


def _header_index_map(ws: openpyxl.worksheet.worksheet.Worksheet) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for c in range(1, ws.max_column + 1):
        val = ws.cell(1, c).value
        if val is not None and str(val).strip():
            mapping[str(val).strip()] = c
    return mapping


def _find_col(hmap: Dict[str, int], *candidates: str) -> Optional[int]:
    for cand in candidates:
        if cand in hmap:
            return hmap[cand]
    return None


def _unescape_excel_text(val: Any) -> str:
    """Read text cell and strip a single leading formula-escape apostrophe if present."""
    s = _clean_str(val)
    if len(s) >= 2 and s[0] == "'":
        rest = s[1:]
        stripped = rest.lstrip(" ")
        if rest[0] in ("\t", "\r", "\n") or stripped.startswith(("=", "@", "+", "-")):
            return rest
    return s


def _infer_step_type(raw_type: str, workcenter: str) -> str:
    """Resolve step_type prioritizing explicit user-edited workcenter over technical type column."""
    wc = workcenter.strip()
    if wc == "外协热处理":
        return "subcontract_ht"
    if wc == "外协表面处理":
        return "subcontract_sf"
    if wc in WORKCENTER_ORDER:
        return "inhouse"
    rt = raw_type.strip().lower()
    if rt in ("inhouse", "subcontract_ht", "subcontract_sf"):
        return rt
    if "热处理" in rt:
        return "subcontract_ht"
    if "表面" in rt:
        return "subcontract_sf"
    return "inhouse"


def _parse_equipment_catalog_sheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
) -> List[EquipmentPreset]:
    """Parse and strictly validate Sheet 7 (设备机时价格库)."""
    hmap = _header_index_map(ws)
    c_code = _find_col(hmap, "设备编码")
    c_name = _find_col(hmap, "设备名称")
    c_wc = _find_col(hmap, "所属工种", "工种")
    c_rate = _find_col(hmap, "机时价格(元/h)", "小时费率(元/h)", "费率(元/h)")
    c_notes = _find_col(hmap, "适用范围与说明", "适用范围与参数说明", "说明", "备注")
    c_img = _find_col(hmap, "图片路径", "设备图片路径", "设备图片")
    if c_code is None or c_name is None or c_wc is None or c_rate is None:
        raise ValueError(
            "工作表「设备机时价格库」缺少必要列（设备编码 / 设备名称 / 所属工种 / 机时价格(元/h)）。"
        )

    presets: List[EquipmentPreset] = []
    seen: set[str] = set()
    for r in range(2, ws.max_row + 1):
        code = _unescape_excel_text(ws.cell(r, c_code).value)
        name = _unescape_excel_text(ws.cell(r, c_name).value)
        wc = _clean_str(ws.cell(r, c_wc).value)
        raw_rate = ws.cell(r, c_rate).value
        notes = _unescape_excel_text(ws.cell(r, c_notes).value) if c_notes else ""
        img_path: Optional[str] = (
            _unescape_excel_text(ws.cell(r, c_img).value) if c_img is not None else None
        )

        if not code and not name and not wc and raw_rate is None:
            continue
        if code in ("合计", "总计", "小计"):
            continue
        if not code:
            raise ValueError(f"工作表「设备机时价格库」第 {r} 行「设备编码」不能为空。")
        if not name:
            raise ValueError(f"工作表「设备机时价格库」第 {r} 行「设备名称」不能为空。")
        rate_val = _strict_nonneg_float(
            raw_rate,
            sheet="设备机时价格库",
            row=r,
            col_name="机时价格(元/h)",
            allow_blank=False,
        )
        assert rate_val is not None
        if code in seen:
            raise ValueError(f"工作表「设备机时价格库」第 {r} 行存在重复设备编码: {code}")
        seen.add(code)
        presets.append(
            EquipmentPreset(
                code=code,
                name=name,
                workcenter=wc,
                hourly_rate=round(rate_val, 2),
                notes=notes,
                image_path=img_path,
            )
        )

    if not presets:
        raise ValueError("工作表「设备机时价格库」不能为空。")
    return presets


def _steps_differ_from_base(
    imported: List[ProcessStep],
    base_steps: List[ProcessStep],
    rates: Optional[ShopRatesConfig],
) -> bool:
    if len(imported) != len(base_steps):
        return True
    for imp, base in zip(imported, base_steps):
        base_wc = base.workcenter.strip()
        base_equip = base.equipment.strip()
        if base.step_type == "inhouse" and base.equipment_code and rates is not None:
            base_eq = rates.get_equipment(base.equipment_code)
            if base_eq is not None:
                base_wc = base_eq.workcenter.strip()
                base_equip = base_eq.name.strip()
        if (
            imp.step_no != base.step_no
            or imp.name.strip() != base.name.strip()
            or imp.workcenter.strip() != base_wc
            or imp.step_type != base.step_type
            or (imp.equipment_code or "") != (base.equipment_code or "")
            or imp.equipment.strip() != base_equip
            or imp.description.strip() != base.description.strip()
        ):
            return True
        if imp.step_type == "inhouse":
            if abs(imp.setup_hours - base.setup_hours) > 0.002:
                return True
            if abs(imp.run_hours_per_unit - base.run_hours_per_unit) > 0.002:
                return True
            if imp.custom_rate_rmb_h is None and base.custom_rate_rmb_h is None:
                continue
            if imp.custom_rate_rmb_h is not None and base.custom_rate_rmb_h is not None:
                if abs(imp.custom_rate_rmb_h - base.custom_rate_rmb_h) > 0.05:
                    return True
            elif imp.custom_rate_rmb_h is not None:
                base_rate = base.effective_rate(rates) if rates is not None else 0.0
                if rates is None or abs(imp.custom_rate_rmb_h - base_rate) > 0.05:
                    return True
            else:
                # base had an explicit custom_rate_rmb_h and imported reverted to library/default
                return True
        else:
            if imp.fixed_cost_rmb is not None and abs(imp.fixed_cost_rmb - base.cost_rmb) > 0.02:
                return True
    return False


def import_reviewed_workbook_with_catalog(
    xlsx_path: str | Path,
    base_parts: Optional[List[PartItem]] = None,
    rates: Optional[ShopRatesConfig] = None,
) -> Tuple[Dict[str, PartReviewOverride], Optional[List[EquipmentPreset]]]:
    """Import review overrides AND optional Sheet 7 equipment catalog from exported Master Excel."""
    path = Path(xlsx_path)
    if not path.exists():
        raise FileNotFoundError(f"已复审 Excel 文件不存在: {path}")

    import openpyxl

    wb_val = openpyxl.load_workbook(path, data_only=True)
    wb_frm = openpyxl.load_workbook(path, data_only=False)
    try:
        has_parts_sheet = "逐件工艺与成本明细" in wb_val.sheetnames
        steps_sheet_name = (
            "全工序明细表"
            if "全工序明细表" in wb_val.sheetnames
            else ("工序级工时明细" if "工序级工时明细" in wb_val.sheetnames else None)
        )
        if not has_parts_sheet and steps_sheet_name is None:
            raise ValueError(
                f"工作簿缺少「逐件工艺与成本明细」与「全工序明细表」，无法导入复审结果: {path.name}"
            )

        imported_catalog: Optional[List[EquipmentPreset]] = None
        if "设备机时价格库" in wb_val.sheetnames:
            imported_catalog = _parse_equipment_catalog_sheet(wb_val["设备机时价格库"])

        effective_rates: Optional[ShopRatesConfig]
        if rates is not None:
            effective_rates = rates.model_copy(deep=True)
            if imported_catalog is not None:
                effective_rates.equipment_catalog = list(imported_catalog)
        elif imported_catalog is not None:
            effective_rates = ShopRatesConfig(equipment_catalog=list(imported_catalog))
        else:
            effective_rates = None

        base_by_dno: Dict[str, PartItem] = {p.drawing_no: p for p in (base_parts or [])}
        overrides: Dict[str, PartReviewOverride] = {}
        sheet3_ht_by_dno: Dict[str, Optional[float]] = {}
        sheet3_sf_by_dno: Dict[str, Optional[float]] = {}

        # 1. Read Part-level review statuses & parameter overrides from Sheet 3
        if has_parts_sheet:
            ws_p = wb_val["逐件工艺与成本明细"]
            hmap = _header_index_map(ws_p)
            c_dno = _find_col(hmap, "图号")
            if c_dno is None:
                raise ValueError("工作表「逐件工艺与成本明细」缺少「图号」列。")
            c_status = _find_col(hmap, "复审状态")
            c_blank = _find_col(hmap, "毛坯单重(kg)")
            c_mprice = _find_col(hmap, "材料单价(元/kg)", "材料单价")
            c_ht = _find_col(hmap, "热处理费(元)")
            c_sf = _find_col(hmap, "表面处理费(元)")
            c_extra = _find_col(hmap, "其他/工装费(元)", "其他费(元)")
            c_note = _find_col(hmap, "复审备注")

            for r in range(2, ws_p.max_row + 1):
                raw_dno = _unescape_excel_text(ws_p.cell(r, c_dno).value)
                if not raw_dno or raw_dno in ("合计", "总计", "小计"):
                    continue

                base = base_by_dno.get(raw_dno)
                status_raw = _clean_str(ws_p.cell(r, c_status).value) if c_status else ""
                status = status_raw if status_raw in REVIEW_STATUS_OPTIONS else "待复审"
                note = _unescape_excel_text(ws_p.cell(r, c_note).value) if c_note else ""

                blank_val = (
                    _strict_nonneg_float(
                        ws_p.cell(r, c_blank).value, sheet="逐件工艺与成本明细", row=r, col_name="毛坯单重(kg)"
                    )
                    if c_blank
                    else None
                )
                mprice_val = (
                    _strict_nonneg_float(
                        ws_p.cell(r, c_mprice).value, sheet="逐件工艺与成本明细", row=r, col_name="材料单价(元/kg)"
                    )
                    if c_mprice
                    else None
                )
                ht_val = (
                    _strict_nonneg_float(
                        ws_p.cell(r, c_ht).value, sheet="逐件工艺与成本明细", row=r, col_name="热处理费(元)"
                    )
                    if c_ht
                    else None
                )
                sf_val = (
                    _strict_nonneg_float(
                        ws_p.cell(r, c_sf).value, sheet="逐件工艺与成本明细", row=r, col_name="表面处理费(元)"
                    )
                    if c_sf
                    else None
                )
                extra_val = (
                    _strict_nonneg_float(
                        ws_p.cell(r, c_extra).value, sheet="逐件工艺与成本明细", row=r, col_name="其他/工装费(元)"
                    )
                    if c_extra
                    else None
                ) or 0.0

                sheet3_ht_by_dno[raw_dno] = ht_val
                sheet3_sf_by_dno[raw_dno] = sf_val

                blank_ov: Optional[float] = None
                mprice_ov: Optional[float] = None
                ht_ov: Optional[float] = None
                sf_ov: Optional[float] = None
                any_param_changed = False

                if base is not None:
                    if blank_val is not None and abs(blank_val - base.blank_weight_kg) > 1e-3:
                        blank_ov = round(blank_val, 4)
                        any_param_changed = True
                    if mprice_val is not None and abs(mprice_val - base.material_unit_price) > 1e-2:
                        mprice_ov = round(mprice_val, 3)
                        any_param_changed = True
                    if ht_val is not None and abs(ht_val - base.heat_treat_cost) > 0.02:
                        ht_ov = round(ht_val, 2)
                        any_param_changed = True
                    if sf_val is not None and abs(sf_val - base.surface_treat_cost) > 0.02:
                        sf_ov = round(sf_val, 2)
                        any_param_changed = True
                    if abs(extra_val - base.extra_cost_rmb) > 0.01:
                        any_param_changed = True
                else:
                    blank_ov = round(blank_val, 4) if blank_val is not None else None
                    mprice_ov = round(mprice_val, 3) if mprice_val is not None else None
                    ht_ov = round(ht_val, 2) if ht_val is not None else None
                    sf_ov = round(sf_val, 2) if sf_val is not None else None

                if any_param_changed and status == "待复审":
                    status = "已调整"

                ov = PartReviewOverride(
                    review_status=status,  # type: ignore[arg-type]
                    reviewer_note=note,
                    blank_weight_override_kg=blank_ov,
                    material_price_override=mprice_ov,
                    heat_treat_cost_override=ht_ov,
                    surface_treat_cost_override=sf_ov,
                    extra_cost_rmb=round(extra_val, 2),
                )
                if not ov.is_empty_default():
                    overrides[raw_dno] = ov

        # 2. Read Process-level edits from Sheet 4 (全工序明细表)
        if steps_sheet_name is not None:
            ws_s = wb_val[steps_sheet_name]
            ws_sf = wb_frm[steps_sheet_name]
            hmap_s = _header_index_map(ws_s)
            cs_dno = _find_col(hmap_s, "图号")
            cs_sno = _find_col(hmap_s, "工序号", "序号")
            cs_name = _find_col(hmap_s, "工序名称")
            cs_wc = _find_col(hmap_s, "工种", "工种/工作中心")
            cs_eq_code = _find_col(hmap_s, "设备编码")
            cs_eq = _find_col(hmap_s, "调用设备", "推荐设备", "设备")
            cs_desc = _find_col(hmap_s, "工序内容与要求", "工序内容")
            cs_smin = _find_col(hmap_s, "准备(分)")
            cs_rmin = _find_col(hmap_s, "单件(分)")
            cs_sh = _find_col(hmap_s, "准备(h)", "准备工时(h)")
            cs_rh = _find_col(hmap_s, "单件(h)", "单件工时(h)")
            cs_rate = _find_col(hmap_s, "机时费率(元/h)", "工种费率(元/h)", "费率(元/h)")
            cs_cost = _find_col(hmap_s, "工序费用(元)")
            cs_type = _find_col(hmap_s, "工序类型")

            if cs_dno is None or cs_name is None or cs_wc is None:
                raise ValueError(f"工作表「{steps_sheet_name}」缺少必要列（图号/工序名称/工种）。")

            steps_by_dno: Dict[str, List[Tuple[ProcessStep, Optional[float]]]] = {}
            for r in range(2, ws_s.max_row + 1):
                raw_dno = _unescape_excel_text(ws_s.cell(r, cs_dno).value)
                if not raw_dno or raw_dno in ("合计", "总计", "小计"):
                    continue

                step_name = _unescape_excel_text(ws_s.cell(r, cs_name).value)
                if not step_name:
                    continue
                wc_name = _clean_str(ws_s.cell(r, cs_wc).value) or "铣削/CNC"
                raw_type = _clean_str(ws_s.cell(r, cs_type).value) if cs_type else ""
                step_type = _infer_step_type(raw_type, wc_name)
                if step_type == "subcontract_ht":
                    wc_name = "外协热处理"
                elif step_type == "subcontract_sf":
                    wc_name = "外协表面处理"
                elif wc_name not in ALL_STEP_WORKCENTERS:
                    wc_name = "铣削/CNC"

                sno_raw = _strict_nonneg_float(
                    ws_s.cell(r, cs_sno).value if cs_sno else None,
                    sheet=steps_sheet_name,
                    row=r,
                    col_name="工序号",
                )
                step_no = (
                    max(1, int(round(sno_raw)))
                    if sno_raw is not None
                    else (len(steps_by_dno.get(raw_dno, [])) + 1) * 10
                )

                equip = _unescape_excel_text(ws_s.cell(r, cs_eq).value) if cs_eq else ""
                desc = _unescape_excel_text(ws_s.cell(r, cs_desc).value) if cs_desc else ""

                if step_type == "inhouse":
                    eq_code_raw = _unescape_excel_text(ws_s.cell(r, cs_eq_code).value) if cs_eq_code else ""
                    eq_code: Optional[str] = eq_code_raw or None
                    if eq_code and effective_rates is not None:
                        matched_eq = effective_rates.get_equipment(eq_code)
                        if matched_eq is None:
                            raise ValueError(
                                f"工作表「{steps_sheet_name}」第 {r} 行「设备编码」在设备机时价格库中不存在: {eq_code}"
                            )
                        eq_code = matched_eq.code
                        base_part = base_by_dno.get(raw_dno)
                        base_match = (
                            next((b for b in base_part.process_steps if b.step_no == step_no), None)
                            if base_part is not None
                            else None
                        )
                        if (
                            matched_eq.workcenter != wc_name
                            and base_match is not None
                            and base_match.equipment_code == eq_code
                            and base_match.workcenter != wc_name
                        ):
                            def_eq = effective_rates.default_equipment_for_workcenter(wc_name)
                            eq_code = def_eq.code if def_eq is not None else None
                            equip = (
                                def_eq.name
                                if def_eq is not None
                                else effective_rates.get_workcenter(wc_name).equipment_label
                            )
                        else:
                            wc_name = matched_eq.workcenter
                            equip = matched_eq.name

                    smin = (
                        _strict_nonneg_float(
                            ws_s.cell(r, cs_smin).value, sheet=steps_sheet_name, row=r, col_name="准备(分)"
                        )
                        if cs_smin
                        else None
                    )
                    rmin = (
                        _strict_nonneg_float(
                            ws_s.cell(r, cs_rmin).value, sheet=steps_sheet_name, row=r, col_name="单件(分)"
                        )
                        if cs_rmin
                        else None
                    )
                    if smin is not None:
                        setup_h = round(smin / 60.0, 4)
                    elif cs_sh:
                        setup_h = (
                            _strict_nonneg_float(
                                ws_s.cell(r, cs_sh).value, sheet=steps_sheet_name, row=r, col_name="准备(h)"
                            )
                            or 0.0
                        )
                    else:
                        setup_h = 0.0

                    if rmin is not None:
                        run_h = round(rmin / 60.0, 4)
                    elif cs_rh:
                        run_h = (
                            _strict_nonneg_float(
                                ws_s.cell(r, cs_rh).value, sheet=steps_sheet_name, row=r, col_name="单件(h)"
                            )
                            or 0.0
                        )
                    else:
                        run_h = 0.0

                    custom_rate: Optional[float] = None
                    if cs_rate is not None:
                        raw_rate_frm = ws_sf.cell(r, cs_rate).value
                        if isinstance(raw_rate_frm, str) and raw_rate_frm.strip().startswith("="):
                            # Live VLOOKUP formula cell -> stays bound to equipment library (no per-step override)
                            custom_rate = None
                        else:
                            rate_val = _strict_nonneg_float(
                                ws_s.cell(r, cs_rate).value,
                                sheet=steps_sheet_name,
                                row=r,
                                col_name="机时费率(元/h)",
                            )
                            if rate_val is not None:
                                if effective_rates is not None:
                                    linked_eq = effective_rates.get_equipment(eq_code) if eq_code else None
                                    expected_rate = (
                                        linked_eq.hourly_rate
                                        if linked_eq is not None
                                        else effective_rates.get_workcenter(wc_name).hourly_rate
                                    )
                                    if abs(rate_val - expected_rate) > 0.05:
                                        custom_rate = round(rate_val, 2)
                                else:
                                    custom_rate = round(rate_val, 2)

                    step = ProcessStep(
                        step_no=step_no,
                        name=step_name,
                        workcenter=wc_name,
                        equipment_code=eq_code,
                        equipment=equip,
                        description=desc,
                        step_type="inhouse",
                        setup_hours=setup_h,
                        run_hours_per_unit=run_h,
                        custom_rate_rmb_h=custom_rate,
                    )
                    steps_by_dno.setdefault(raw_dno, []).append((step, None))
                else:
                    raw_cost = (
                        _strict_nonneg_float(
                            ws_s.cell(r, cs_cost).value, sheet=steps_sheet_name, row=r, col_name="工序费用(元)"
                        )
                        if cs_cost
                        else None
                    )
                    step = ProcessStep(
                        step_no=step_no,
                        name=step_name,
                        workcenter=wc_name,
                        equipment_code=None,
                        equipment=equip,
                        description=desc,
                        step_type=step_type,  # type: ignore[arg-type]
                        setup_hours=0.0,
                        run_hours_per_unit=0.0,
                        total_hours=0.0,
                        fixed_cost_rmb=round(raw_cost, 2) if raw_cost is not None else None,
                    )
                    steps_by_dno.setdefault(raw_dno, []).append((step, raw_cost))

            for dno, imp_pairs in steps_by_dno.items():
                base = base_by_dno.get(dno)
                imp_steps: List[ProcessStep] = []

                if base is not None:
                    # Match subcontract steps against base steps: leave fixed_cost_rmb=None when unchanged
                    # so untouched subcontract steps continue scaling with batch_sets and rate presets.
                    base_ht_steps = [s for s in base.process_steps if s.step_type == "subcontract_ht"]
                    base_sf_steps = [s for s in base.process_steps if s.step_type == "subcontract_sf"]
                    ht_cursor = 0
                    sf_cursor = 0
                    s4_ht_costs: List[float] = []
                    s4_sf_costs: List[float] = []

                    for st, raw_cost in imp_pairs:
                        if st.step_type == "subcontract_ht":
                            c_val = round(raw_cost, 2) if raw_cost is not None else 0.0
                            s4_ht_costs.append(c_val)
                            matched_base = base_ht_steps[ht_cursor] if ht_cursor < len(base_ht_steps) else None
                            ht_cursor += 1
                            if matched_base is not None and abs(c_val - matched_base.cost_rmb) <= 0.02:
                                st.fixed_cost_rmb = None
                            else:
                                st.fixed_cost_rmb = c_val
                        elif st.step_type == "subcontract_sf":
                            c_val = round(raw_cost, 2) if raw_cost is not None else 0.0
                            s4_sf_costs.append(c_val)
                            matched_base = base_sf_steps[sf_cursor] if sf_cursor < len(base_sf_steps) else None
                            sf_cursor += 1
                            if matched_base is not None and abs(c_val - matched_base.cost_rmb) <= 0.02:
                                st.fixed_cost_rmb = None
                            else:
                                st.fixed_cost_rmb = c_val
                        imp_steps.append(st)

                    # Reconcile Sheet 3 vs Sheet 4 subcontract overrides explicitly
                    s3_ht = sheet3_ht_by_dno.get(dno)
                    s3_sf = sheet3_sf_by_dno.get(dno)
                    s4_ht_sum = round(sum(s4_ht_costs), 2)
                    s4_sf_sum = round(sum(s4_sf_costs), 2)

                    if not _steps_differ_from_base(imp_steps, base.process_steps, effective_rates):
                        continue

                    ov = overrides.get(dno) or PartReviewOverride()
                    ov.custom_steps = imp_steps

                    # HT reconciliation: if Sheet 4 edited HT differently from Sheet 3 & base, Sheet 4 wins
                    if s4_ht_costs:
                        s4_ht_changed_vs_base = abs(s4_ht_sum - base.heat_treat_cost) > 0.02
                        s4_ht_changed_vs_s3 = s3_ht is None or abs(s4_ht_sum - s3_ht) > 0.02
                        if s4_ht_changed_vs_base and s4_ht_changed_vs_s3:
                            ov.heat_treat_cost_override = None
                    elif base_ht_steps and (s3_ht is None or abs(s3_ht - base.heat_treat_cost) <= 0.02):
                        # User deleted the subcontract_ht row in Sheet 4
                        ov.heat_treat_cost_override = 0.0

                    # SF reconciliation: if Sheet 4 edited SF differently from Sheet 3 & base, Sheet 4 wins
                    if s4_sf_costs:
                        s4_sf_changed_vs_base = abs(s4_sf_sum - base.surface_treat_cost) > 0.02
                        s4_sf_changed_vs_s3 = s3_sf is None or abs(s4_sf_sum - s3_sf) > 0.02
                        if s4_sf_changed_vs_base and s4_sf_changed_vs_s3:
                            ov.surface_treat_cost_override = None
                    elif base_sf_steps and (s3_sf is None or abs(s3_sf - base.surface_treat_cost) <= 0.02):
                        ov.surface_treat_cost_override = 0.0

                    if ov.review_status == "待复审":
                        ov.review_status = "已调整"
                    overrides[dno] = ov
                else:
                    imp_steps = [st for st, _ in imp_pairs]
                    ov = overrides.get(dno) or PartReviewOverride()
                    ov.custom_steps = imp_steps
                    # Reconcile Sheet 3 vs Sheet 4 even without base_parts
                    s3_ht = sheet3_ht_by_dno.get(dno)
                    s3_sf = sheet3_sf_by_dno.get(dno)
                    s4_ht_steps = [s for s in imp_steps if s.step_type == "subcontract_ht"]
                    s4_sf_steps = [s for s in imp_steps if s.step_type == "subcontract_sf"]
                    if s4_ht_steps and s3_ht is not None:
                        s4_ht_sum = round(sum(s.fixed_cost_rmb or 0.0 for s in s4_ht_steps), 2)
                        if abs(s4_ht_sum - s3_ht) > 0.02:
                            ov.heat_treat_cost_override = None
                    if s4_sf_steps and s3_sf is not None:
                        s4_sf_sum = round(sum(s.fixed_cost_rmb or 0.0 for s in s4_sf_steps), 2)
                        if abs(s4_sf_sum - s3_sf) > 0.02:
                            ov.surface_treat_cost_override = None
                    overrides[dno] = ov

        return overrides, imported_catalog
    finally:
        wb_val.close()
        wb_frm.close()


def import_reviewed_workbook(
    xlsx_path: str | Path,
    base_parts: Optional[List[PartItem]] = None,
    rates: Optional[ShopRatesConfig] = None,
) -> Dict[str, PartReviewOverride]:
    """Import user-edited review statuses, parameter overrides, and process steps from exported Master Excel."""
    overrides, _ = import_reviewed_workbook_with_catalog(
        xlsx_path, base_parts=base_parts, rates=rates
    )
    return overrides


# =============================================================================
# Standalone .bp2sw.json Sidecar Directory Loader (Zero bp2sw Dependency)
# =============================================================================
_logger = logging.getLogger(__name__)
_SIDECAR_CANONICAL_SCHEMA_VERSION = 1
_SIDECAR_LEGACY_SCHEMA_VERSION = "bp2sw.sidecar.v1"
_SIDECAR_SUFFIX = ".bp2sw.json"
_SIDECAR_IGNORED_DIRS = frozenset({".preview", ".bp2sw", ".git", "__pycache__", "_previews"})
_PREVIEWABLE_SOURCE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".pdf"})


def _sidecar_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _is_safe_source_filename(raw_name: object) -> Optional[str]:
    if not isinstance(raw_name, str):
        return None
    cleaned = raw_name.strip()
    if not cleaned or _has_control_chars(cleaned):
        return None
    if "/" in cleaned or "\\" in cleaned:
        return None
    if cleaned in (".", ".."):
        return None
    if (
        os.path.isabs(cleaned)
        or PurePosixPath(cleaned).is_absolute()
        or PureWindowsPath(cleaned).is_absolute()
        or bool(PureWindowsPath(cleaned).drive)
    ):
        return None
    return cleaned


def _has_symlink_component(base_dir: Path, parts: List[str]) -> bool:
    cur = base_dir
    for part in parts:
        if part == "..":
            cur = cur.parent
        else:
            cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def _resolve_sidecar_rel_safe(
    base_dir: Path,
    root_resolved: Path,
    raw_rel: str,
    *,
    allow_single_parent: bool = False,
) -> Optional[Path]:
    """Resolve a sidecar relative path strictly within root_resolved (blocks traversal & symlink escapes)."""
    cleaned = str(raw_rel or "").strip()
    if not cleaned or _has_control_chars(cleaned):
        return None
    if (
        cleaned.startswith(("/", "\\"))
        or PurePosixPath(cleaned).is_absolute()
        or PureWindowsPath(cleaned).is_absolute()
        or bool(PureWindowsPath(cleaned).drive)
    ):
        return None
    parts = [p for p in cleaned.replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return None
    if allow_single_parent:
        if parts.count("..") > 1 or (".." in parts and parts[0] != ".."):
            return None
    else:
        if ".." in parts:
            return None
    if _has_symlink_component(base_dir, parts):
        return None
    try:
        candidate = (base_dir / PurePosixPath(*parts)).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(root_resolved):
        return None
    return candidate


def _resolve_contained_artifact(
    sc_dir: Path,
    raw_rel: object,
) -> Tuple[Optional[Path], bool]:
    """Resolve an artifact path strictly within sc_dir (returns (path, rejected_flag))."""
    if raw_rel is None:
        return None, False
    if not isinstance(raw_rel, str):
        return None, True
    cleaned = raw_rel.strip()
    if not cleaned:
        return None, False
    resolved = _resolve_sidecar_rel_safe(sc_dir, sc_dir, cleaned, allow_single_parent=False)
    if resolved is None:
        return None, True
    return resolved, False


def _clean_tags(raw_tags: object) -> List[str]:
    if not isinstance(raw_tags, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if isinstance(item, str):
            val = item.strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)
    return out


def _sidecar_stem(sc_path: Path) -> str:
    name = sc_path.name
    if name.lower().endswith(_SIDECAR_SUFFIX):
        return name[: -len(_SIDECAR_SUFFIX)]
    return sc_path.stem


def _parse_canonical_sidecar_v1(
    sc_path: Path,
    data: Dict[str, Any],
    root_resolved: Path,
) -> Optional[PartItem]:
    if data.get("manual_non_part"):
        return None

    spec_dict = data.get("spec") if isinstance(data.get("spec"), dict) else {}
    if spec_dict.get("is_non_part"):
        return None
    spec_cat_raw = str(spec_dict.get("category") or "").strip()
    if spec_cat_raw.lower() == "non_part":
        return None

    sc_dir = sc_path.parent.resolve()
    title_attrs = data.get("title_block_attrs") if isinstance(data.get("title_block_attrs"), dict) else {}
    if not title_attrs and isinstance(spec_dict.get("title_block_attrs"), dict):
        title_attrs = spec_dict["title_block_attrs"]

    raw_src_name = data.get("source_filename")
    safe_src_name = _is_safe_source_filename(raw_src_name)
    src_fallback_stem = Path(safe_src_name).stem if safe_src_name else _sidecar_stem(sc_path)

    raw_dno = _normalize_drawing_no(
        data.get("drawing_number")
        or spec_dict.get("drawing_number")
        or title_attrs.get("图号")
        or src_fallback_stem
    )
    if not raw_dno:
        return None

    part_name = _clean_str(data.get("part_name")) or _clean_str(spec_dict.get("part_name")) or raw_dno
    material = _clean_str(data.get("material")) or _clean_str(spec_dict.get("material")) or "Q235-A"
    bom_qty_parsed = _parse_int(data.get("bom_qty"))
    qty = bom_qty_parsed if (bom_qty_parsed is not None and bom_qty_parsed >= 1) else 1
    custom_group = data.get("custom_group")
    module_group = custom_group.strip() if isinstance(custom_group, str) else ""
    tags = _clean_tags(data.get("tags"))
    raw_user_notes = data.get("notes")
    reviewer_note = raw_user_notes.strip() if isinstance(raw_user_notes, str) else ""

    part_type, dims, features, tols = _extract_bp2sw_spec(spec_dict)
    raw_notes = spec_dict.get("technical_notes")
    notes = (
        [str(n).strip() for n in raw_notes if n is not None and not isinstance(n, (bool, dict, list)) and str(n).strip()]
        if isinstance(raw_notes, list)
        else []
    )
    ht_raw = str(spec_dict.get("heat_treatment") or "")
    combined_text = " | ".join([ht_raw, *notes])
    heat_treat = _extract_heat_treatment(combined_text, is_weldment=(part_type == "weldment"))
    surface = _extract_surface_finish(
        combined_text, is_weldment=(part_type == "weldment"), drawing_no=raw_dno
    )
    note_tols = _TOL_PATTERN.findall(combined_text)
    merged_tols = list(dict.fromkeys([*tols, *note_tols]))

    # Weight priority: calculated_mass_kg > bom_weight_kg > spec.blueprint_weight_kg > 0.0
    calc_mass = _parse_float(data.get("calculated_mass_kg")) or 0.0
    bom_weight = _parse_float(data.get("bom_weight_kg")) or 0.0
    spec_weight = _parse_float(spec_dict.get("blueprint_weight_kg")) or 0.0
    nominal_weight = 0.0
    if bom_weight > 0.0:
        nominal_weight = round(bom_weight, 4)
    elif spec_weight > 0.0:
        nominal_weight = round(spec_weight, 4)

    verified_weight: Optional[float] = None
    if calc_mass > 0.0:
        verified_weight = round(calc_mass, 4)
        weight_source = "SW 3D实测质量"
    elif bom_weight > 0.0:
        verified_weight = round(bom_weight, 4)
        weight_source = "BOM清单单重"
    elif spec_weight > 0.0:
        verified_weight = round(spec_weight, 4)
        weight_source = "图纸标题栏单重"
    else:
        weight_source = "未提供单重"

    # Freshness check against <sc_path.parent.parent>/<source_filename>
    verify_notes: List[str] = []
    valid_src_path: Optional[Path] = None
    expected_sha_raw = data.get("source_sha256")
    expected_sha = expected_sha_raw.strip().lower() if isinstance(expected_sha_raw, str) else ""

    if safe_src_name is None:
        verify_notes.append("源图纸文件名无效或越界，已拒绝读取")
    else:
        cand_src = sc_path.parent.parent / safe_src_name
        try:
            src_is_symlink = cand_src.is_symlink() or sc_path.parent.parent.is_symlink()
            src_resolved = cand_src.resolve()
            src_in_bounds = src_resolved.is_relative_to(root_resolved)
        except OSError:
            src_is_symlink = True
            src_resolved = cand_src
            src_in_bounds = False

        if src_is_symlink or not src_in_bounds:
            verify_notes.append("源图纸为符号链接或超出根目录范围，已拒绝读取")
        elif not src_resolved.is_file():
            verify_notes.append(f"源图纸缺失: {safe_src_name}")
        else:
            valid_src_path = src_resolved
            if not expected_sha:
                verify_notes.append("缺少源图哈希")
            else:
                try:
                    actual_sha = _sidecar_sha256(src_resolved).lower()
                    if actual_sha != expected_sha:
                        verify_notes.append("源图纸已变更，伴生数据可能过期")
                except OSError:
                    verify_notes.append(f"无法读取源图纸校验哈希: {safe_src_name}")

    # Artifact resolution strictly inside sc_dir (rejecting symlinks & traversal)
    artifacts = data.get("artifacts") if isinstance(data.get("artifacts"), dict) else {}
    upright_path: Optional[str] = None
    cand_upright, rejected_upright = _resolve_contained_artifact(sc_dir, artifacts.get("preview_upright"))
    if rejected_upright:
        verify_notes.append("预览图路径越界或为符号链接，已拦截")
    elif cand_upright is not None and cand_upright.is_file():
        upright_path = str(cand_upright)

    has_3d = False
    cand_sldprt, rejected_sldprt = _resolve_contained_artifact(sc_dir, artifacts.get("sldprt"))
    if rejected_sldprt:
        verify_notes.append("3D模型路径越界或为符号链接，已拦截")
        has_3d = calc_mass > 0.0
    elif cand_sldprt is not None and (cand_sldprt.is_file() or calc_mass > 0.0):
        has_3d = True
    elif calc_mass > 0.0:
        has_3d = True

    bp_path: Optional[str] = None
    if valid_src_path is not None and valid_src_path.suffix.lower() in _PREVIEWABLE_SOURCE_EXTS:
        bp_path = str(valid_src_path)
    elif upright_path is not None:
        bp_path = upright_path

    part_subtype = _detect_part_subtype(part_type, part_name, dims)
    roughness = _clean_str(spec_dict.get("default_roughness")) or "Ra12.5"
    has_pw, pw_notes = _detect_post_weld_deferred(
        spec_dict, {}, notes, str(spec_dict.get("blank_hint") or ""), part_type == "weldment"
    )

    return PartItem(
        drawing_no=raw_dno,
        safe_id=_safe_id(raw_dno),
        name=part_name,
        module=module_group or "通用模块",
        category="焊接件" if part_type == "weldment" else "钢件",
        material=material,
        qty=qty,
        is_weldment_parent=(part_type == "weldment"),
        nominal_weight_kg=nominal_weight,
        verified_weight_kg=verified_weight,
        weight_source=weight_source,
        blank_hint=str(spec_dict.get("blank_hint") or "").strip(),
        features_summary="；".join(features),
        tolerances="；".join(merged_tols[:6]),
        roughness=roughness,
        heat_treatment=heat_treat,
        surface_finish=surface,
        upright_image=upright_path,
        blueprint_path=bp_path,
        raw_spec_path=str(sc_path),
        reviewer_note=reviewer_note,
        part_type=part_type,
        part_subtype=part_subtype,
        geometry_dims=dims,
        tech_notes=notes,
        verification_notes="；".join(verify_notes),
        has_json_spec=bool(spec_dict),
        has_post_weld_deferred_features=has_pw,
        post_weld_deferred_notes=pw_notes,
        spec_category=spec_cat_raw,
        module_group=module_group,
        tags=tags,
        has_3d_model=has_3d,
    )


def _parse_legacy_sidecar_v1(
    sc_path: Path,
    data: Dict[str, Any],
    root_resolved: Path,
) -> Optional[PartItem]:
    source = data.get("source")
    if not isinstance(source, dict):
        return None
    if source.get("is_non_part"):
        return None

    spec_dict = data.get("spec") if isinstance(data.get("spec"), dict) else {}
    modeling = data.get("modeling") if isinstance(data.get("modeling"), dict) else {}
    artifacts = modeling.get("artifacts") if isinstance(modeling.get("artifacts"), dict) else {}
    output_layout = str(data.get("output_layout") or "per_file_folder")
    sc_dir = sc_path.parent.resolve()

    title_attrs = source.get("title_block_attrs") if isinstance(source.get("title_block_attrs"), dict) else {}
    raw_dno = _normalize_drawing_no(
        spec_dict.get("drawing_number")
        or title_attrs.get("图号")
        or Path(str(source.get("filename") or _sidecar_stem(sc_path))).stem
    )
    if not raw_dno:
        return None
    part_name = _clean_str(spec_dict.get("part_name")) or raw_dno
    material = _clean_str(spec_dict.get("material")) or "Q235-A"

    part_type, dims, features, tols = _extract_bp2sw_spec(spec_dict)
    raw_notes = spec_dict.get("technical_notes")
    notes = (
        [str(n).strip() for n in raw_notes if n is not None and not isinstance(n, (bool, dict, list)) and str(n).strip()]
        if isinstance(raw_notes, list)
        else []
    )
    ht_raw = str(spec_dict.get("heat_treatment") or "")
    combined_text = " | ".join([ht_raw, *notes])
    heat_treat = _extract_heat_treatment(combined_text, is_weldment=(part_type == "weldment"))
    surface = _extract_surface_finish(
        combined_text, is_weldment=(part_type == "weldment"), drawing_no=raw_dno
    )
    note_tols = _TOL_PATTERN.findall(combined_text)
    merged_tols = list(dict.fromkeys([*tols, *note_tols]))

    calc_mass = _parse_float(modeling.get("calculated_mass_kg")) or 0.0
    spec_weight = _parse_float(spec_dict.get("blueprint_weight_kg"))
    verified_weight: Optional[float] = None
    weight_source = "未提供单重"
    if calc_mass > 0.0:
        verified_weight = round(calc_mass, 4)
        weight_source = "SW 3D实测质量"
    elif spec_weight is not None and spec_weight > 0.0:
        verified_weight = round(spec_weight, 4)
        weight_source = "图纸标题栏单重"

    verify_notes: List[str] = []
    src_rel = str(source.get("rel_path_from_sidecar") or "")
    expected_sha = str(source.get("sha256") or "").strip().lower()
    resolved_src = _resolve_sidecar_rel_safe(
        sc_dir,
        root_resolved,
        src_rel,
        allow_single_parent=(output_layout == "per_file_folder"),
    )
    if resolved_src is None:
        verify_notes.append("源图纸路径无效或越界，已拒绝读取")
    elif not resolved_src.is_file():
        verify_notes.append(f"源图纸缺失: {resolved_src.name}")
    elif not expected_sha:
        verify_notes.append("缺少源图哈希")
    else:
        try:
            actual_sha = _sidecar_sha256(resolved_src).lower()
            if actual_sha != expected_sha:
                verify_notes.append("源图纸已变更，伴生数据可能过期")
        except OSError:
            verify_notes.append(f"无法读取源图纸校验哈希: {resolved_src.name}")

    upright_path: Optional[str] = None
    cand_img, rejected_img = _resolve_contained_artifact(sc_dir, artifacts.get("upright_image"))
    if rejected_img:
        verify_notes.append("预览图路径越界或为符号链接，已拦截")
    elif cand_img is not None and cand_img.is_file():
        upright_path = str(cand_img)

    bp_path: Optional[str] = None
    if resolved_src is not None and resolved_src.is_file():
        bp_path = str(resolved_src)
    elif upright_path is not None:
        bp_path = upright_path

    cand_part, rejected_part = _resolve_contained_artifact(sc_dir, artifacts.get("part"))
    has_3d = False
    if rejected_part:
        verify_notes.append("3D模型路径越界或为符号链接，已拦截")
        has_3d = calc_mass > 0.0
    elif cand_part is not None and (cand_part.is_file() or calc_mass > 0.0):
        has_3d = True
    elif calc_mass > 0.0:
        has_3d = True

    part_subtype = _detect_part_subtype(part_type, part_name, dims)
    roughness = _clean_str(spec_dict.get("default_roughness")) or "Ra12.5"
    spec_cat = _clean_str(spec_dict.get("category"))
    has_pw, pw_notes = _detect_post_weld_deferred(
        spec_dict, {}, notes, str(spec_dict.get("blank_hint") or ""), part_type == "weldment"
    )

    return PartItem(
        drawing_no=raw_dno,
        safe_id=_safe_id(raw_dno),
        name=part_name,
        category="焊接件" if part_type == "weldment" else "钢件",
        material=material,
        qty=1,
        is_weldment_parent=(part_type == "weldment"),
        nominal_weight_kg=spec_weight if (spec_weight is not None and spec_weight > 0.0) else 0.0,
        verified_weight_kg=verified_weight,
        weight_source=weight_source,
        blank_hint=str(spec_dict.get("blank_hint") or "").strip(),
        features_summary="；".join(features),
        tolerances="；".join(merged_tols[:6]),
        roughness=roughness,
        heat_treatment=heat_treat,
        surface_finish=surface,
        upright_image=upright_path,
        blueprint_path=bp_path,
        raw_spec_path=str(sc_path),
        part_type=part_type,
        part_subtype=part_subtype,
        geometry_dims=dims,
        tech_notes=notes,
        verification_notes="；".join(verify_notes),
        has_json_spec=bool(spec_dict),
        has_post_weld_deferred_features=has_pw,
        post_weld_deferred_notes=pw_notes,
        spec_category=spec_cat,
        has_3d_model=has_3d,
    )


def load_parts_from_sidecar_dir(
    root_dir: str | Path,
    *,
    recursive: bool = True,
) -> List[PartItem]:
    """Load PartItem objects from *.bp2sw.json sidecars (schema_version 1 or legacy) without importing bp2sw."""
    root = Path(root_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Sidecar 根目录不存在: {root}")
    root_resolved = root.resolve()

    sidecar_files: List[Path] = []
    if not recursive:
        sidecar_files = sorted(
            p for p in root.iterdir() if p.is_file() and p.name.lower().endswith(_SIDECAR_SUFFIX)
        )
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            base = Path(dirpath)
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if d.lower() not in _SIDECAR_IGNORED_DIRS and not (base / d).is_symlink()
            ]
            for fname in sorted(filenames):
                if fname.lower().endswith(_SIDECAR_SUFFIX):
                    sidecar_files.append(base / fname)

    parts: List[PartItem] = []
    for sc_path in sorted(sidecar_files, key=lambda p: str(p).lower()):
        if sc_path.is_symlink():
            _logger.warning("Skipping symlinked sidecar file: %s", sc_path)
            continue
        try:
            if not sc_path.resolve().is_relative_to(root_resolved):
                _logger.warning("Skipping out-of-root sidecar file: %s", sc_path)
                continue
            data = json.loads(sc_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            _logger.warning("Skipping corrupt or unreadable sidecar %s: %s", sc_path, exc)
            continue
        if not isinstance(data, dict):
            _logger.warning("Skipping non-object sidecar JSON: %s", sc_path)
            continue

        ver = data.get("schema_version")
        item: Optional[PartItem] = None
        if not isinstance(ver, bool) and ver == _SIDECAR_CANONICAL_SCHEMA_VERSION:
            item = _parse_canonical_sidecar_v1(sc_path, data, root_resolved)
        elif ver == _SIDECAR_LEGACY_SCHEMA_VERSION:
            item = _parse_legacy_sidecar_v1(sc_path, data, root_resolved)
        else:
            continue
        if item is not None:
            parts.append(item)
    return parts
