"""Exporters for 8-sheet Master Excel workbook, GB/T process cards (MD & HTML), and customer quotations."""

from __future__ import annotations

import base64
import datetime as _dt
import html
import io
import json
import logging
import math
import os
import re
import tempfile
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageOps, UnidentifiedImageError

from mfg_quote import ALL_STEP_WORKCENTERS, REVIEW_STATUS_OPTIONS
from mfg_quote.models import (
    PartItem,
    PartReviewOverride,
    ProcessStep,
    ProjectAnalysisResult,
    ShopRatesConfig,
)
from mfg_quote.scheduler import build_production_schedule


_HEADER_FILL = PatternFill("solid", fgColor="1E293B")
_SUBHEADER_FILL = PatternFill("solid", fgColor="334155")
_TOTAL_FILL = PatternFill("solid", fgColor="E2E8F0")
_ACCENT_FILL = PatternFill("solid", fgColor="DBEAFE")
_CRIT_FILL = PatternFill("solid", fgColor="FEE2E2")
_WARN_FILL = PatternFill("solid", fgColor="FEF3C7")
_INFO_FILL = PatternFill("solid", fgColor="E0F2FE")
_BOTTLENECK_FILL = PatternFill("solid", fgColor="FFEDD5")
_HT_STEP_FILL = PatternFill("solid", fgColor="FEF9C3")
_SF_STEP_FILL = PatternFill("solid", fgColor="E0F2FE")
_REVIEWED_FILL = PatternFill("solid", fgColor="DCFCE7")
_ADJUSTED_FILL = PatternFill("solid", fgColor="EDE9FE")

_TITLE_FONT = Font(name="Microsoft YaHei", size=14, bold=True, color="0F172A")
_HEADER_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
_BODY_FONT = Font(name="Microsoft YaHei", size=10, color="1E293B")
_BOLD_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")
_CRIT_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="B91C1C")
_WARN_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="B45309")

_THIN_SIDE = Side(style="thin", color="CBD5E1")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_RMB_FMT = "#,##0.00"
_QTY_FMT = "#,##0"
_DEC1_FMT = "0.0"
_DEC2_FMT = "0.00"
_DEC3_FMT = "0.000"
_PCT_FMT = "0.0%"

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _safe_excel_text(value: str) -> str:
    """Prevent Excel formula injection from untrusted text fields while preserving benign placeholders."""
    s = str(value or "")
    if not s:
        return s
    if s[0] in ("\t", "\r", "\n"):
        return f"'{s}"
    stripped = s.lstrip(" ")
    if stripped.startswith(("=", "@")):
        return f"'{s}"
    if stripped.startswith(("+", "-")) and len(stripped) > 1:
        return f"'{s}"
    return s


def _sanitize_filename(text: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", str(text or "").strip())
    cleaned = cleaned.replace("..", "_")
    return cleaned.strip("._ ") or "part"


_FORMULA_UNESCAPE_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _unescape_excel_text(value: object) -> str:
    s = str(value if value is not None else "")
    if len(s) >= 2 and s[0] == "'" and (s[1] in _FORMULA_UNESCAPE_PREFIXES or s[1:].lstrip(" ").startswith(("=", "@", "+", "-"))):
        return s[1:]
    return s


def _normalize_match_key(raw: str) -> str:
    s = str(raw or "").strip().upper()
    s = re.sub(r"[\s_\-]+", "", s)
    return s


def _safe_non_neg_float(value: object, field_name: str, *, allow_none: bool = False) -> Optional[float]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_none:
            return None
        return 0.0
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 数值无效: {value!r}")
    if isinstance(value, (int, float)):
        fval = float(value)
    else:
        txt = str(value).strip().replace(",", "").replace("¥", "").replace("￥", "")
        if txt in ("-", "--", "N/A", "n/a"):
            return None if allow_none else 0.0
        try:
            fval = float(txt)
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是有效数字: {value!r}") from exc
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{field_name} 必须为非负有限数: {value!r}")
    return fval


def _blended_hourly_rate(part: PartItem) -> float:
    tot_h = part.total_process_hours
    if tot_h <= 0.0:
        return 0.0
    return round((part.machining_cost + part.welding_cost) / tot_h, 2)


def _filter_result_parts(
    result: ProjectAnalysisResult,
    selected_drawing_nos: Optional[Sequence[str]] = None,
) -> List[PartItem]:
    if selected_drawing_nos is None:
        return list(result.parts)
    wanted = {str(d or "").strip() for d in selected_drawing_nos if str(d or "").strip()}
    if not wanted:
        return []
    return [p for p in result.parts if p.drawing_no in wanted]


def _cjk_display_width(value: object) -> float:
    if value is None:
        return 0.0
    s = str(value)
    if s.startswith("="):
        return 12.0
    width = 0.0
    for ch in s:
        width += 2.05 if ord(ch) > 127 else 1.05
    return width


def _auto_fit_columns(ws: openpyxl.worksheet.worksheet.Worksheet, min_w: float = 8.0, max_w: float = 46.0) -> None:
    col_widths: Dict[int, float] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            w = _cjk_display_width(cell.value)
            col_widths[cell.column] = max(col_widths.get(cell.column, min_w), w)
    for col_idx, w in col_widths.items():
        letter = get_column_letter(col_idx)
        ws.column_dimensions[letter].width = min(max_w, max(min_w, w + 3.0))


def _style_header_row(ws: openpyxl.worksheet.worksheet.Worksheet, row_idx: int, col_count: int) -> None:
    ws.row_dimensions[row_idx].height = 26
    for c in range(1, col_count + 1):
        cell = ws.cell(row_idx, c)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _CELL_BORDER


def _encode_equipment_jpeg(
    image_path: Path,
    max_size: Tuple[int, int],
    quality: int = 80,
) -> Optional[Tuple[bytes, Tuple[int, int]]]:
    """Decode, orient, flatten alpha to white, resize, and encode JPEG bytes for HTML/Excel embedding."""
    try:
        with Image.open(image_path) as raw_img:
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img.copy()
        rgb.thumbnail(max_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), rgb.size
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ):
        return None


def _style_data_range(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    start_row: int,
    end_row: int,
    col_count: int,
) -> None:
    for r in range(start_row, end_row + 1):
        for c in range(1, col_count + 1):
            cell = ws.cell(r, c)
            if cell.font == Font():
                cell.font = _BODY_FONT
            elif not cell.font.bold:
                cell.font = _BODY_FONT
            cell.border = _CELL_BORDER
            if cell.alignment.vertical is None:
                cell.alignment = Alignment(vertical="center")


def export_master_workbook(result: ProjectAnalysisResult, out_xlsx: str | Path) -> Path:
    """Export the 8-sheet Master Process, Cost, Validation, Schedule, Equipment, and Material/Treatment Library Excel workbook."""
    out_path = Path(out_xlsx)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    batch_sets = result.rates.batch_sets

    wb = openpyxl.Workbook()
    ws_overview = wb.active
    ws_overview.title = "总成本与报价汇总"
    ws_audit = wb.create_sheet("原表错漏校验清单")
    ws_parts = wb.create_sheet("逐件工艺与成本明细")
    ws_steps = wb.create_sheet("全工序明细表")
    ws_pur = wb.create_sheet("外购件与标准件报价表")
    ws_sched = wb.create_sheet("工种负荷与交期排程")
    ws_equip = wb.create_sheet("设备机时价格库")
    ws_base = wb.create_sheet("材料与外协基础参数库")

    # =========================================================================
    # Sheet 7: 设备机时价格库 (7 columns: A..G; A..E unchanged for Sheet 4 VLOOKUP)
    # =========================================================================
    equip_headers = [
        "设备编码",
        "设备名称",
        "所属工种",
        "机时价格(元/h)",
        "适用范围与说明",
        "图片路径",
        "设备实景图",
    ]
    ws_equip.append(equip_headers)
    _style_header_row(ws_equip, 1, len(equip_headers))
    ws_equip.freeze_panes = "A2"

    for idx, eq in enumerate(result.rates.equipment_catalog, start=2):
        ws_equip.append([
            _safe_excel_text(eq.code),
            _safe_excel_text(eq.name),
            _safe_excel_text(eq.workcenter),
            eq.hourly_rate,
            _safe_excel_text(eq.notes),
            _safe_excel_text(eq.image_path or ""),
            "",
        ])
        ws_equip.cell(idx, 4).number_format = _RMB_FMT
        ws_equip.row_dimensions[idx].height = 54

        resolved_img = eq.resolve_image_path()
        if resolved_img is not None:
            encoded = _encode_equipment_jpeg(resolved_img, (92, 69), quality=82)
            if encoded is not None:
                img_bytes, (img_w, img_h) = encoded
                xl_img = XLImage(io.BytesIO(img_bytes))
                xl_img.width = img_w
                xl_img.height = img_h
                ws_equip.add_image(xl_img, f"G{idx}")

    eq_last = len(result.rates.equipment_catalog) + 1
    if eq_last >= 2:
        _style_data_range(ws_equip, 2, eq_last, len(equip_headers))
    _auto_fit_columns(ws_equip, max_w=54.0)
    ws_equip.column_dimensions["G"].width = 16.0

    # =========================================================================
    # Sheet 8: 材料与外协基础参数库 (8 columns: A..H) — two-section transparency sheet
    # =========================================================================
    ws_base.merge_cells("A1:H1")
    ws_base["A1"] = "一、原材料与毛坯单价基础参数库"
    ws_base["A1"].font = _TITLE_FONT
    ws_base["A1"].fill = _ACCENT_FILL
    ws_base["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws_base.row_dimensions[1].height = 26

    mat_headers = [
        "材料编码", "材料名称", "材料类别", "匹配关键词",
        "密度(g/cm³)", "单价(元/kg)", "默认毛坯系数", "适用范围与说明",
    ]
    for c_idx, h_txt in enumerate(mat_headers, start=1):
        ws_base.cell(2, c_idx, h_txt)
    _style_header_row(ws_base, 2, len(mat_headers))

    mat_row = 3
    for m in result.rates.material_catalog:
        ws_base.cell(mat_row, 1, _safe_excel_text(m.code))
        ws_base.cell(mat_row, 2, _safe_excel_text(m.name))
        ws_base.cell(mat_row, 3, _safe_excel_text(m.category))
        ws_base.cell(mat_row, 4, _safe_excel_text(m.keywords))
        ws_base.cell(mat_row, 5, m.density_g_cm3).number_format = _DEC2_FMT
        ws_base.cell(mat_row, 6, m.price_per_kg).number_format = _RMB_FMT
        ws_base.cell(mat_row, 7, m.blank_ratio).number_format = _DEC2_FMT
        ws_base.cell(mat_row, 8, _safe_excel_text(m.notes))
        mat_row += 1
    mat_last = mat_row - 1
    if mat_last >= 3:
        _style_data_range(ws_base, 3, mat_last, len(mat_headers))

    tr_title_row = mat_last + 2
    ws_base.merge_cells(f"A{tr_title_row}:H{tr_title_row}")
    ws_base[f"A{tr_title_row}"] = "二、外协热处理与表面处理费率基础参数库"
    ws_base[f"A{tr_title_row}"].font = _TITLE_FONT
    ws_base[f"A{tr_title_row}"].fill = _ACCENT_FILL
    ws_base[f"A{tr_title_row}"].alignment = Alignment(horizontal="left", vertical="center")
    ws_base.row_dimensions[tr_title_row].height = 26

    tr_hdr_row = tr_title_row + 1
    tr_headers = [
        "工艺代码", "工艺名称", "处理类别", "匹配关键词",
        "单价(元/kg)", "最低批费(元)", "周期(工作日)", "工艺范围与说明",
    ]
    for c_idx, h_txt in enumerate(tr_headers, start=1):
        ws_base.cell(tr_hdr_row, c_idx, h_txt)
    _style_header_row(ws_base, tr_hdr_row, len(tr_headers))

    tr_row = tr_hdr_row + 1
    for tr in result.rates.treatment_catalog:
        kind_cn = "热处理" if tr.kind == "heat_treat" else "表面处理"
        ws_base.cell(tr_row, 1, _safe_excel_text(tr.code))
        ws_base.cell(tr_row, 2, _safe_excel_text(tr.name))
        ws_base.cell(tr_row, 3, kind_cn)
        ws_base.cell(tr_row, 4, _safe_excel_text(tr.keywords))
        ws_base.cell(tr_row, 5, tr.price_per_kg).number_format = _RMB_FMT
        ws_base.cell(tr_row, 6, tr.batch_min_rmb).number_format = _RMB_FMT
        ws_base.cell(tr_row, 7, tr.lead_days).number_format = _DEC1_FMT
        ws_base.cell(tr_row, 8, _safe_excel_text(tr.notes))
        tr_row += 1
    tr_last = tr_row - 1
    if tr_last >= tr_hdr_row + 1:
        _style_data_range(ws_base, tr_hdr_row + 1, tr_last, len(tr_headers))
        for r_i in range(tr_hdr_row + 1, tr_last + 1):
            kind_val = ws_base.cell(r_i, 3).value
            ws_base.cell(r_i, 3).fill = _HT_STEP_FILL if kind_val == "热处理" else _SF_STEP_FILL
    ws_base.freeze_panes = "A3"
    _auto_fit_columns(ws_base, max_w=54.0)

    included_parts = [p for p in result.parts if p.included_in_cost]
    excluded_parts = [p for p in result.parts if not p.included_in_cost]

    # =========================================================================
    # Sheet 3: 逐件工艺与成本明细 (29 columns: A..AC) — strictly included parts
    # =========================================================================
    parts_headers = [
        "复审状态", "图号", "名称", "所属模块", "类别", "材料",
        "单台件数", "批次总件数", "焊接父件", "原表净重(kg)", "核验净重(kg)",
        "毛坯规格", "毛坯单重(kg)", "材料单价(元/kg)", "工序路线简览",
        "热处理", "表面处理", "合计工时(h)",
        "材料/辅料费(元)", "机加工费(元)", "铆焊费(元)", "热处理费(元)", "表面处理费(元)", "其他/工装费(元)",
        "核算单件成本(元)", "核算批次成本(元)", "原表参考(元)", "与原表差额(元)", "复审备注",
    ]
    ws_parts.append(parts_headers)
    _style_header_row(ws_parts, 1, len(parts_headers))
    ws_parts.freeze_panes = "D2"

    for idx, p in enumerate(included_parts, start=2):
        orig_scaled = round((p.orig_total_cost or 0.0) * batch_sets, 2)
        ws_parts.append([
            p.review_status,
            _safe_excel_text(p.drawing_no),
            _safe_excel_text(p.name),
            _safe_excel_text(p.module),
            _safe_excel_text(p.category),
            _safe_excel_text(p.material),
            p.qty,
            f"=G{idx}*{batch_sets}",
            "是" if p.is_weldment_parent else "否",
            p.nominal_weight_kg,
            p.effective_weight_kg,
            _safe_excel_text(p.blank_spec),
            p.blank_weight_kg,
            p.material_unit_price,
            _safe_excel_text(p.route_summary),
            _safe_excel_text(p.heat_treatment),
            _safe_excel_text(p.surface_finish),
            p.total_process_hours,
            p.material_cost,
            p.machining_cost,
            p.welding_cost,
            p.heat_treat_cost,
            p.surface_treat_cost,
            p.extra_cost_rmb,
            f"=IF(H{idx}>0,Z{idx}/H{idx},0)",
            f"=SUM(S{idx}:X{idx})",
            orig_scaled,
            f"=Z{idx}-AA{idx}",
            _safe_excel_text(p.reviewer_note),
        ])
        for col_i in (10, 11, 13):
            ws_parts.cell(idx, col_i).number_format = _DEC3_FMT
        ws_parts.cell(idx, 14).number_format = _DEC2_FMT
        ws_parts.cell(idx, 18).number_format = _DEC2_FMT
        for col_i in (19, 20, 21, 22, 23, 24, 25, 26, 27, 28):
            ws_parts.cell(idx, col_i).number_format = _RMB_FMT

        st_cell = ws_parts.cell(idx, 1)
        st_cell.alignment = Alignment(horizontal="center", vertical="center")
        if p.review_status == "已复审":
            st_cell.fill = _REVIEWED_FILL
        elif p.review_status == "已调整":
            st_cell.fill = _ADJUSTED_FILL
        elif p.review_status == "存疑待核":
            st_cell.fill = _WARN_FILL

    parts_last_data = len(included_parts) + 1
    parts_tot_row = parts_last_data + 1
    ws_parts.cell(parts_tot_row, 2, "合计")
    ws_parts.cell(parts_tot_row, 3, f"共 {len(included_parts)} 种零件")
    if included_parts:
        ws_parts.cell(parts_tot_row, 7, f"=SUM(G2:G{parts_last_data})")
        ws_parts.cell(parts_tot_row, 8, f"=SUM(H2:H{parts_last_data})")
        for col_i, col_let in (
            (18, "R"),
            (19, "S"), (20, "T"), (21, "U"), (22, "V"), (23, "W"), (24, "X"),
            (26, "Z"), (27, "AA"), (28, "AB"),
        ):
            ws_parts.cell(parts_tot_row, col_i, f"=SUM({col_let}2:{col_let}{parts_last_data})")
            ws_parts.cell(parts_tot_row, col_i).number_format = _DEC2_FMT if col_i == 18 else _RMB_FMT
    _style_data_range(ws_parts, 2, parts_tot_row, len(parts_headers))
    for c in range(1, len(parts_headers) + 1):
        ws_parts.cell(parts_tot_row, c).fill = _TOTAL_FILL
        ws_parts.cell(parts_tot_row, c).font = _BOLD_FONT
    _auto_fit_columns(ws_parts)

    # =========================================================================
    # Sheet 4: 全工序明细表 (18 columns: A..R)
    # =========================================================================
    steps_headers = [
        "复审状态", "图号", "零件名称", "批次件数", "工序号", "工序名称",
        "工种", "设备编码", "调用设备", "工序内容与要求",
        "准备(分)", "单件(分)", "准备(h)", "单件(h)", "合计(h)",
        "机时费率(元/h)", "工序费用(元)", "工序类型",
    ]
    ws_steps.append(steps_headers)
    _style_header_row(ws_steps, 1, len(steps_headers))
    ws_steps.freeze_panes = "D2"

    step_row = 2
    for p in included_parts:
        tot_qty = p.qty * batch_sets
        for st in p.process_steps:
            is_inhouse = st.step_type == "inhouse"
            wc_rate = result.rates.get_workcenter(st.workcenter).hourly_rate if is_inhouse else 0.0
            has_linked_eq = bool(
                is_inhouse
                and st.equipment_code
                and result.rates.get_equipment(st.equipment_code) is not None
                and st.custom_rate_rmb_h is None
                and eq_last >= 2
            )
            if has_linked_eq:
                rate_cell_val: object = (
                    f"=IFERROR(VLOOKUP(H{step_row},'设备机时价格库'!$A$2:$D${eq_last},4,FALSE),{wc_rate})"
                )
            elif is_inhouse:
                rate_cell_val = st.effective_rate(result.rates)
            else:
                rate_cell_val = 0.0

            setup_min = round(st.setup_hours * 60.0, 2) if is_inhouse else 0.0
            run_min = round(st.run_hours_per_unit * 60.0, 2) if is_inhouse else 0.0
            ws_steps.append([
                p.review_status,
                _safe_excel_text(p.drawing_no),
                _safe_excel_text(p.name),
                tot_qty,
                st.step_no,
                _safe_excel_text(st.name),
                _safe_excel_text(st.workcenter),
                _safe_excel_text(st.equipment_code or "") if is_inhouse else "",
                _safe_excel_text(st.equipment),
                _safe_excel_text(st.description),
                setup_min,
                run_min,
                f"=K{step_row}/60" if is_inhouse else 0.0,
                f"=L{step_row}/60" if is_inhouse else 0.0,
                f"=M{step_row}+N{step_row}*D{step_row}" if is_inhouse else 0.0,
                rate_cell_val,
                f"=O{step_row}*P{step_row}" if is_inhouse else st.cost_rmb,
                st.step_type,
            ])
            ws_steps.cell(step_row, 11).number_format = _DEC1_FMT
            ws_steps.cell(step_row, 12).number_format = _DEC1_FMT
            for col_i in (13, 14, 15):
                ws_steps.cell(step_row, col_i).number_format = _DEC2_FMT
            for col_i in (16, 17):
                ws_steps.cell(step_row, col_i).number_format = _RMB_FMT

            if st.step_type == "subcontract_ht":
                for c in range(1, len(steps_headers) + 1):
                    ws_steps.cell(step_row, c).fill = _HT_STEP_FILL
            elif st.step_type == "subcontract_sf":
                for c in range(1, len(steps_headers) + 1):
                    ws_steps.cell(step_row, c).fill = _SF_STEP_FILL
            step_row += 1

    steps_last_data = step_row - 1
    ws_steps.cell(step_row, 2, "合计")
    if steps_last_data >= 2:
        ws_steps.cell(step_row, 15, f"=SUM(O2:O{steps_last_data})")
        ws_steps.cell(step_row, 15).number_format = _DEC2_FMT
        ws_steps.cell(step_row, 17, f"=SUM(Q2:Q{steps_last_data})")
        ws_steps.cell(step_row, 17).number_format = _RMB_FMT
    _style_data_range(ws_steps, 2, step_row, len(steps_headers))
    for c in range(1, len(steps_headers) + 1):
        ws_steps.cell(step_row, c).fill = _TOTAL_FILL
        ws_steps.cell(step_row, c).font = _BOLD_FONT
    _auto_fit_columns(ws_steps)

    # =========================================================================
    # Sheet 5: 外购件与标准件报价表
    # =========================================================================
    pur_headers = [
        "编号", "名称", "规格型号", "类别",
        "单台数量", "批次数量", "估算单价(元)", "批次小计(元)",
        "采购周期(天)", "供应商/备注",
    ]
    ws_pur.append(pur_headers)
    _style_header_row(ws_pur, 1, len(pur_headers))
    ws_pur.freeze_panes = "C2"

    for idx, item in enumerate(result.purchased_items, start=2):
        ws_pur.append([
            _safe_excel_text(item.code),
            _safe_excel_text(item.name),
            _safe_excel_text(item.spec),
            _safe_excel_text(item.category),
            item.qty,
            f"=E{idx}*{batch_sets}",
            item.unit_price_rmb,
            f"=F{idx}*G{idx}",
            item.lead_days,
            _safe_excel_text(item.supplier_note),
        ])
        ws_pur.cell(idx, 7).number_format = _RMB_FMT
        ws_pur.cell(idx, 8).number_format = _RMB_FMT
        ws_pur.cell(idx, 9).number_format = _DEC2_FMT

    pur_last_data = len(result.purchased_items) + 1
    pur_tot_row = pur_last_data + 1
    ws_pur.cell(pur_tot_row, 1, "合计")
    if result.purchased_items:
        ws_pur.cell(pur_tot_row, 8, f"=SUM(H2:H{pur_last_data})")
    else:
        ws_pur.cell(pur_tot_row, 8, 0.0)
    ws_pur.cell(pur_tot_row, 8).number_format = _RMB_FMT
    _style_data_range(ws_pur, 2, pur_tot_row, len(pur_headers))
    for c in range(1, len(pur_headers) + 1):
        ws_pur.cell(pur_tot_row, c).fill = _TOTAL_FILL
        ws_pur.cell(pur_tot_row, c).font = _BOLD_FONT
    _auto_fit_columns(ws_pur)

    # =========================================================================
    # Sheet 2: 原表错漏校验清单
    # =========================================================================
    audit_headers = ["严重级别", "图号", "问题类别", "详细校验说明", "原表金额影响(元)"]
    ws_audit.append(audit_headers)
    _style_header_row(ws_audit, 1, len(audit_headers))
    ws_audit.freeze_panes = "A2"

    for idx, f in enumerate(result.audit_findings, start=2):
        ws_audit.append([
            f.severity,
            _safe_excel_text(f.drawing_no),
            _safe_excel_text(f.category),
            _safe_excel_text(f.description),
            f.financial_impact_rmb,
        ])
        ws_audit.cell(idx, 5).number_format = _RMB_FMT
        sev_cell = ws_audit.cell(idx, 1)
        if f.severity == "CRITICAL":
            sev_cell.fill = _CRIT_FILL
            sev_cell.font = _CRIT_FONT
        elif f.severity == "WARNING":
            sev_cell.fill = _WARN_FILL
            sev_cell.font = _WARN_FONT
        else:
            sev_cell.fill = _INFO_FILL
            sev_cell.font = _BOLD_FONT

    audit_last_data = len(result.audit_findings) + 1
    audit_tot_row = audit_last_data + 1
    ws_audit.cell(audit_tot_row, 1, "净额合计")
    ws_audit.cell(audit_tot_row, 2, f"共 {len(result.audit_findings)} 项")
    if result.audit_findings:
        ws_audit.cell(audit_tot_row, 5, f"=SUM(E2:E{audit_last_data})")
    else:
        ws_audit.cell(audit_tot_row, 5, 0.0)
    ws_audit.cell(audit_tot_row, 5).number_format = _RMB_FMT
    _style_data_range(ws_audit, 2, audit_tot_row, len(audit_headers))
    for c in range(1, len(audit_headers) + 1):
        ws_audit.cell(audit_tot_row, c).fill = _TOTAL_FILL
        ws_audit.cell(audit_tot_row, c).font = _BOLD_FONT
    _auto_fit_columns(ws_audit, max_w=64.0)

    # =========================================================================
    # Sheet 6: 工种负荷与交期排程
    # =========================================================================
    wc_headers = [
        "工种/工作中心", "总工时(h)", "设备台数", "日班工时(h)", "有效效率",
        "有效日产能(h/天)", "负荷天数(天)", "负荷占比", "是否瓶颈", "工种加工费用(元)",
    ]
    ws_sched.append(wc_headers)
    _style_header_row(ws_sched, 1, len(wc_headers))
    ws_sched.freeze_panes = "A2"

    for idx, w in enumerate(result.workcenter_loads, start=2):
        ws_sched.append([
            w.workcenter,
            w.total_hours,
            w.machine_count,
            w.daily_hours,
            w.efficiency,
            f"=C{idx}*D{idx}*E{idx}",
            f"=IF(F{idx}>0,B{idx}/F{idx},0)",
            w.utilization_pct / 100.0,
            "瓶颈工种" if w.is_bottleneck else "正常",
            w.total_cost_rmb,
        ])
        ws_sched.cell(idx, 2).number_format = _DEC2_FMT
        ws_sched.cell(idx, 5).number_format = _PCT_FMT
        ws_sched.cell(idx, 6).number_format = _DEC2_FMT
        ws_sched.cell(idx, 7).number_format = _DEC2_FMT
        ws_sched.cell(idx, 8).number_format = _PCT_FMT
        ws_sched.cell(idx, 10).number_format = _RMB_FMT
        if w.is_bottleneck:
            for c in range(1, len(wc_headers) + 1):
                ws_sched.cell(idx, c).fill = _BOTTLENECK_FILL
                ws_sched.cell(idx, c).font = _CRIT_FONT

    wc_last_row = len(result.workcenter_loads) + 1
    wc_tot_row = wc_last_row + 1
    ws_sched.cell(wc_tot_row, 1, "合计")
    if result.workcenter_loads:
        ws_sched.cell(wc_tot_row, 2, f"=SUM(B2:B{wc_last_row})")
        ws_sched.cell(wc_tot_row, 10, f"=SUM(J2:J{wc_last_row})")
    ws_sched.cell(wc_tot_row, 2).number_format = _DEC2_FMT
    ws_sched.cell(wc_tot_row, 10).number_format = _RMB_FMT
    _style_data_range(ws_sched, 2, wc_tot_row, len(wc_headers))
    for c in range(1, len(wc_headers) + 1):
        ws_sched.cell(wc_tot_row, c).fill = _TOTAL_FILL
        ws_sched.cell(wc_tot_row, c).font = _BOLD_FONT

    stage_hdr_row = wc_tot_row + 3
    stage_headers = ["阶段序号", "生产阶段", "开始工作日", "工期(天)", "结束工作日", "关键路径", "主要工种", "阶段说明"]
    for c, h in enumerate(stage_headers, start=1):
        ws_sched.cell(stage_hdr_row, c, h)
    _style_header_row(ws_sched, stage_hdr_row, len(stage_headers))

    for offset, st in enumerate(result.schedule_stages, start=1):
        r = stage_hdr_row + offset
        ws_sched.cell(r, 1, st.stage_no)
        ws_sched.cell(r, 2, st.name)
        ws_sched.cell(r, 3, st.start_day)
        ws_sched.cell(r, 4, st.duration_days)
        ws_sched.cell(r, 5, f"=C{r}+D{r}")
        ws_sched.cell(r, 6, "关键路径" if st.is_critical else "并行路径")
        ws_sched.cell(r, 7, "、".join(st.workcenters))
        ws_sched.cell(r, 8, _safe_excel_text(st.description))
        for ci in (3, 4, 5):
            ws_sched.cell(r, ci).number_format = _DEC2_FMT

    stage_end_row = stage_hdr_row + len(result.schedule_stages)
    _style_data_range(ws_sched, stage_hdr_row + 1, stage_end_row, len(stage_headers))

    lead_row = stage_end_row + 2
    ws_sched.cell(lead_row, 1, "交期预测结论").font = _BOLD_FONT
    ws_sched.cell(lead_row, 2, f"瓶颈工种：{result.bottleneck_workcenter}").font = _BOLD_FONT
    ws_sched.cell(lead_row, 3, "预计总工作日").font = _BOLD_FONT
    ws_sched.cell(lead_row, 4, f"=MAX(E{stage_hdr_row + 1}:E{stage_end_row})").number_format = _DEC2_FMT
    ws_sched.cell(lead_row, 5, "预计日历天(5天/周)").font = _BOLD_FONT
    ws_sched.cell(lead_row, 6, result.total_calendar_days).number_format = _QTY_FMT
    _auto_fit_columns(ws_sched, max_w=54.0)

    # =========================================================================
    # Sheet 1: 总成本与报价汇总 (Executive Dashboard with Live Formulas)
    # =========================================================================
    ws_overview.merge_cells("A1:E1")
    ws_overview["A1"] = f"{_safe_excel_text(result.project_name)} — 制造工艺、成本核算与生产排程汇总"
    ws_overview["A1"].font = _TITLE_FONT
    ws_overview["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws_overview.row_dimensions[1].height = 30

    ws_overview["A2"] = "费率方案"
    ws_overview["B2"] = _safe_excel_text(
        f"{result.rates.preset_name} | 核算方案：{result.active_scheme_name}"
        f"（计入 {result.included_part_types} / 排除 {result.excluded_part_types} 种）"
    )
    ws_overview["C2"] = f"核算批量：{batch_sets} 台/套"
    ws_overview["D2"] = (
        f"人工复审：{result.reviewed_part_count}/{result.total_part_types} 已复审"
        f" | 已调整 {result.adjusted_part_count} | 存疑 {result.flagged_part_count}"
    )
    ws_overview["E2"] = f"生成日期：{_dt.date.today().isoformat()}"

    ov_headers = ["成本/报价项目", "金额 / 数值", "参数/说明", "占比(占直接成本)", "来源追踪"]
    for c_idx, h_text in enumerate(ov_headers, start=1):
        ws_overview.cell(4, c_idx, h_text)
    _style_header_row(ws_overview, 4, len(ov_headers))

    grand_label = "八、最终含税总报价" if result.rates.include_vat else "八、最终未税总报价"
    rows_clean = [
        # Row 5..11: Self-made breakdown
        (
            "一、自制件核算总成本",
            f"='逐件工艺与成本明细'!Z{parts_tot_row}",
            (
                f"计入 {result.included_part_types} / 排除 {result.excluded_part_types} 种，共 {result.total_piece_count} 件（已核验规格 {result.specs_verified_count} 种）"
                if result.excluded_part_types > 0
                else f"共 {result.included_part_types} 种 / {result.total_piece_count} 件（已核验规格 {result.specs_verified_count} 种）"
            ),
            "=IF($B$14>0,B5/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  ├─ 原材料与焊接辅料费（零重复计价）",
            f"='逐件工艺与成本明细'!S{parts_tot_row}",
            f"单台叶件净重 {result.total_net_weight_kg:.1f} kg，毛坯重 {result.total_blank_weight_kg:.1f} kg",
            "=IF($B$14>0,B6/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  ├─ 机械加工费",
            f"='逐件工艺与成本明细'!T{parts_tot_row}",
            "下料/车/铣/CNC/龙门镗铣/钻攻插槽/精密磨削",
            "=IF($B$14>0,B7/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  ├─ 铆焊组对及焊接费",
            f"='逐件工艺与成本明细'!U{parts_tot_row}",
            "焊接结构件坡口、组对、CO2气保焊及校形",
            "=IF($B$14>0,B8/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  ├─ 外协热处理费",
            f"='逐件工艺与成本明细'!V{parts_tot_row}",
            "T235 / T265 调质 / 42HRC / 48HRC / 焊后去应力退火",
            "=IF($B$14>0,B9/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  ├─ 外协表面处理费",
            f"='逐件工艺与成本明细'!W{parts_tot_row}",
            "发蓝处理与防锈涂装",
            "=IF($B$14>0,B10/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        (
            "  └─ 其他/工装及人工调整费",
            f"='逐件工艺与成本明细'!X{parts_tot_row}",
            "专用夹具、模具摊销或其他人工附加费用",
            "=IF($B$14>0,B11/$B$14,0)",
            "逐件工艺与成本明细",
        ),
        # Row 12: Final assembly
        (
            "二、整机总装、电气试车与涂装费",
            result.final_assembly_cost,
            f"{result.final_assembly_hours:.1f} h × ¥{result.rates.effective_assembly_rate():.0f}/h",
            "=IF($B$14>0,B12/$B$14,0)",
            "工种负荷与交期排程",
        ),
        # Row 13: Purchased
        (
            "三、外购件与标准件采购费",
            f"='外购件与标准件报价表'!H{pur_tot_row}",
            f"电机/减速机/轴承/电控/紧固件（{len(result.purchased_items)} 项）",
            "=IF($B$14>0,B13/$B$14,0)",
            "外购件与标准件报价表",
        ),
        # Row 14: Direct cost subtotal
        ("直接制造成本小计（一+二+三）", "=B5+B12+B13", "全部直接材料、人工、设备、外协及外购成本", 1.0, "自动汇总"),
        # Row 15: Overhead
        (
            f"四、制造与管理费用（{result.rates.overhead_pct:.1f}%）",
            f"=B14*{result.rates.overhead_pct / 100.0:.4f}",
            f"按直接成本 × {result.rates.overhead_pct:.1f}%",
            "=IF($B$14>0,B15/$B$14,0)",
            "费率参数配置",
        ),
        # Row 16: Profit
        (
            f"五、合理利润（{result.rates.profit_pct:.1f}%）",
            f"=(B14+B15)*{result.rates.profit_pct / 100.0:.4f}",
            f"按(直接成本+管费) × {result.rates.profit_pct:.1f}%",
            "=IF($B$14>0,B16/$B$14,0)",
            "费率参数配置",
        ),
        # Row 17: Excl VAT
        ("六、未税报价合计", "=B14+B15+B16", "不含增值税报价总额", "", "自动汇总"),
        # Row 18: VAT
        (
            f"七、增值税（{result.rates.vat_pct:.1f}%）" if result.rates.include_vat else "七、增值税（未勾选含税）",
            f"=B17*{result.rates.vat_pct / 100.0:.4f}" if result.rates.include_vat else 0.0,
            "13% 增值税专票" if result.rates.include_vat else "不含税报价",
            "",
            "税务参数",
        ),
        # Row 19: Grand Total
        (grand_label, "=B17+B18", f"单台折合报价：¥{result.unit_machine_quote:,.2f}/台", "", "最终报价"),
        # Row 20: Original reference comparison
        (
            "参考：原表参考(Z25-20)自制汇总及差额",
            f"='逐件工艺与成本明细'!AA{parts_tot_row}",
            "右列为核算自制总成本与原表差额 (B5-B20)",
            "=B5-B20",
            "原表参考对比",
        ),
        # Row 21: Validation impact
        (
            "参考：原表错漏校验净额影响",
            f"='原表错漏校验清单'!E{audit_tot_row}",
            f"共检出 {len(result.audit_findings)} 项原表错漏问题",
            "",
            "原表错漏校验清单",
        ),
        # Row 22: Review progress
        (
            "参考：人工复审与调参进度",
            f"{result.reviewed_part_count} / {result.total_part_types} 已复审",
            f"已调整 {result.adjusted_part_count} 种 | 存疑待核 {result.flagged_part_count} 种",
            "",
            "逐件工艺与成本明细",
        ),
        # Row 23: Lead time
        (
            "参考：预计生产交期（工作日 / 日历天）",
            f"{result.total_working_days:.1f} 工作日 / {result.total_calendar_days} 日历天",
            f"总制造工时 {result.total_hours:.1f} h，瓶颈工种：{result.bottleneck_workcenter}",
            "",
            "工种负荷与交期排程",
        ),
    ]
    for r_offset, row_vals in enumerate(rows_clean, start=5):
        for c_idx, val in enumerate(row_vals, start=1):
            ws_overview.cell(r_offset, c_idx, val)
        if r_offset <= 21:
            ws_overview.cell(r_offset, 2).number_format = _RMB_FMT
        if row_vals[3] != "":
            ws_overview.cell(r_offset, 4).number_format = _RMB_FMT if r_offset == 20 else _PCT_FMT

    _style_data_range(ws_overview, 5, 23, len(ov_headers))
    for highlight_row in (5, 14, 17, 19):
        for c in range(1, len(ov_headers) + 1):
            ws_overview.cell(highlight_row, c).fill = _ACCENT_FILL if highlight_row == 19 else _TOTAL_FILL
            ws_overview.cell(highlight_row, c).font = _BOLD_FONT
    ws_overview.freeze_panes = "A5"
    _auto_fit_columns(ws_overview, max_w=54.0)

    # =========================================================================
    # Optional Sheet 9: 未计入本方案零件清单 (only appended when excluded > 0)
    # =========================================================================
    if excluded_parts:
        ws_excl = wb.create_sheet("未计入本方案零件清单")
        excl_headers = [
            "图号", "名称", "材料", "单台件数", "批次件数",
            "工序路线简览", "参考工时(h)", "参考材料费(元)",
            "参考加工/焊费(元)", "参考热/表处理费(元)", "参考批次成本(元)", "未计入原因",
        ]
        ws_excl.append(excl_headers)
        _style_header_row(ws_excl, 1, len(excl_headers))
        ws_excl.freeze_panes = "C2"

        for idx_e, p in enumerate(excluded_parts, start=2):
            tot_qty = p.qty * batch_sets
            mach_weld = round(p.machining_cost + p.welding_cost, 2)
            ht_sf = round(p.heat_treat_cost + p.surface_treat_cost, 2)
            ws_excl.append([
                _safe_excel_text(p.drawing_no),
                _safe_excel_text(p.name),
                _safe_excel_text(p.material),
                p.qty,
                tot_qty,
                _safe_excel_text(p.route_summary),
                p.total_process_hours,
                p.material_cost,
                mach_weld,
                ht_sf,
                p.batch_cost,
                "当前方案不计入总成本",
            ])
            ws_excl.cell(idx_e, 7).number_format = _DEC2_FMT
            for col_i in (8, 9, 10, 11):
                ws_excl.cell(idx_e, col_i).number_format = _RMB_FMT

        excl_last = len(excluded_parts) + 1
        excl_tot_row = excl_last + 1
        ws_excl.cell(excl_tot_row, 1, "参考合计")
        ws_excl.cell(excl_tot_row, 2, f"共 {len(excluded_parts)} 种未计入")
        ws_excl.cell(excl_tot_row, 4, f"=SUM(D2:D{excl_last})")
        ws_excl.cell(excl_tot_row, 5, f"=SUM(E2:E{excl_last})")
        ws_excl.cell(excl_tot_row, 7, f"=SUM(G2:G{excl_last})").number_format = _DEC2_FMT
        for col_i, col_let in ((8, "H"), (9, "I"), (10, "J"), (11, "K")):
            ws_excl.cell(excl_tot_row, col_i, f"=SUM({col_let}2:{col_let}{excl_last})").number_format = _RMB_FMT
        _style_data_range(ws_excl, 2, excl_tot_row, len(excl_headers))
        for c in range(1, len(excl_headers) + 1):
            ws_excl.cell(excl_tot_row, c).fill = _TOTAL_FILL
            ws_excl.cell(excl_tot_row, c).font = _BOLD_FONT
        _auto_fit_columns(ws_excl, max_w=50.0)

    wb.save(out_path)
    return out_path


def _format_card_equipment(st: ProcessStep) -> str:
    if st.equipment_code:
        return f"[{st.equipment_code}] {st.equipment}"
    return st.equipment


def _render_part_markdown(part: PartItem, batch_sets: int) -> str:
    total_qty = part.qty * batch_sets
    lines = [
        f"# 机械加工工艺过程卡 — {part.drawing_no} {part.name}",
        "",
        "| 字段 | 内容 | 字段 | 内容 |",
        "| :--- | :--- | :--- | :--- |",
        f"| **图号** | `{part.drawing_no}` | **零件名称** | {part.name} |",
        f"| **所属模块** | {part.module} | **复审状态** | {part.review_status} |",
        f"| **材料牌号** | {part.material} | **单台/批次件数** | {part.qty} 件 / {total_qty} 件 |",
        f"| **净重(原表/核验)** | {part.nominal_weight_kg:.3f} kg / {part.effective_weight_kg:.3f} kg | **毛坯规格** | {part.blank_spec} |",
        f"| **毛坯单重 / 单价** | {part.blank_weight_kg:.3f} kg / ¥{part.material_unit_price:.2f}/kg | **默认粗糙度** | {part.roughness} |",
        f"| **热处理要求** | {part.heat_treatment or '无'} | **表面处理** | {part.surface_finish or '无'} |",
        f"| **关键公差** | {part.tolerances or 'GB/T 1804-m'} | **主要特征** | {part.features_summary or '-'} |",
        "",
        "## 工艺路线与工时费用定额",
        "",
        "| 工序号 | 工序名称 | 工种 | 调用设备 | 工序内容与工艺要求 | 准备(分) | 单件(分) | 合计(h) | 工序费用(元) |",
        "| :---: | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for st in part.process_steps:
        desc = st.description.replace("|", "\\|")
        equip_lbl = _format_card_equipment(st).replace("|", "\\|")
        lines.append(
            f"| {st.step_no} | {st.name} | {st.workcenter} | {equip_lbl} | {desc} | "
            f"{st.setup_minutes:.1f} | {st.run_minutes_per_unit:.1f} | {st.total_hours:.2f} | {st.cost_rmb:,.2f} |"
        )
    lines.extend([
        "",
        "## 成本核算汇总",
        "",
        f"- 材料/辅料费：`¥{part.material_cost:,.2f}`",
        f"- 机加工费：`¥{part.machining_cost:,.2f}` | 铆焊费：`¥{part.welding_cost:,.2f}`",
        f"- 外协热处理费：`¥{part.heat_treat_cost:,.2f}` | 外协表面处理费：`¥{part.surface_treat_cost:,.2f}`",
        f"- 其他/工装费：`¥{part.extra_cost_rmb:,.2f}`",
        f"- **核算批次成本**：`¥{part.batch_cost:,.2f}`（核算单件成本 `¥{part.unit_cost:,.2f}`）",
        "",
    ])
    if part.reviewer_note:
        lines.append(f"> 复审备注：{part.reviewer_note}")
        lines.append("")
    return "\n".join(lines)


def _esc(val: object) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def render_part_markdown(part: PartItem, batch_sets: int) -> str:
    """Render one part's GB/T process card as Markdown."""
    return _render_part_markdown(part, batch_sets)


def render_process_cards_html(result: ProjectAnalysisResult) -> str:
    """Render the printable multi-part HTML process book (including equipment gallery)."""
    batch_sets = result.rates.batch_sets
    toc_items: List[str] = []
    card_sections: List[str] = []

    for idx, part in enumerate(result.parts, start=1):
        anchor = f"part-{idx}"
        toc_items.append(
            f'<li><a href="#{anchor}">[{_esc(part.review_status)}] {_esc(part.drawing_no)} — {_esc(part.name)} '
            f'({part.qty * batch_sets}件, ¥{part.batch_cost:,.2f})</a></li>'
        )

        rows_html = []
        for st in part.process_steps:
            row_cls = (
                " class='sub-ht'"
                if st.step_type == "subcontract_ht"
                else (" class='sub-sf'" if st.step_type == "subcontract_sf" else "")
            )
            rows_html.append(
                f"<tr{row_cls}>"
                f"<td class='center'>{st.step_no}</td>"
                f"<td>{_esc(st.name)}</td>"
                f"<td>{_esc(st.workcenter)}</td>"
                f"<td>{_esc(_format_card_equipment(st))}</td>"
                f"<td>{_esc(st.description)}</td>"
                f"<td class='num'>{st.setup_minutes:.1f}</td>"
                f"<td class='num'>{st.run_minutes_per_unit:.1f}</td>"
                f"<td class='num'>{st.total_hours:.2f}</td>"
                f"<td class='num'>¥{st.cost_rmb:,.2f}</td>"
                "</tr>"
            )

        note_html = (
            f"<div class='note-strip'>复审备注：{_esc(part.reviewer_note)}</div>"
            if part.reviewer_note
            else ""
        )

        card_sections.append(
            f"""
            <section class="card" id="{anchor}">
              <div class="card-header">
                <h2>GB/T 机械加工工艺过程卡 — {_esc(part.drawing_no)} {_esc(part.name)}</h2>
                <span class="badge">{_esc(part.review_status)} | {_esc(part.module)} | {_esc(part.category)}</span>
              </div>
              <table class="meta-table">
                <tr>
                  <th>图号</th><td>{_esc(part.drawing_no)}</td>
                  <th>材料牌号 / 单价</th><td>{_esc(part.material)} (¥{part.material_unit_price:.2f}/kg)</td>
                  <th>单台/批次件数</th><td>{part.qty} / {part.qty * batch_sets} 件</td>
                </tr>
                <tr>
                  <th>核验净重 / 毛坯单重</th><td>{part.effective_weight_kg:.3f} kg / {part.blank_weight_kg:.3f} kg</td>
                  <th>毛坯规格</th><td colspan="3">{_esc(part.blank_spec)}</td>
                </tr>
                <tr>
                  <th>热处理 / 表面处理</th><td>{_esc(part.heat_treatment or '无')} / {_esc(part.surface_finish or '无')}</td>
                  <th>默认粗糙度 / 公差</th><td>{_esc(part.roughness)} | {_esc(part.tolerances or 'GB/T 1804-m')}</td>
                  <th>特征摘要</th><td>{_esc(part.features_summary or '-')}</td>
                </tr>
              </table>
              <table class="steps-table">
                <thead>
                  <tr>
                    <th>工序号</th><th>工序名称</th><th>工种</th><th>设备</th><th>工序内容</th>
                    <th>准备(分)</th><th>单件(分)</th><th>合计(h)</th><th>费用(元)</th>
                  </tr>
                </thead>
                <tbody>
                  {''.join(rows_html)}
                </tbody>
              </table>
              <div class="cost-strip">
                材料/辅料费: <b>¥{part.material_cost:,.2f}</b> |
                机加工费: <b>¥{part.machining_cost:,.2f}</b> |
                铆焊费: <b>¥{part.welding_cost:,.2f}</b> |
                外协热处理费: <b>¥{part.heat_treat_cost:,.2f}</b> |
                外协表面处理费: <b>¥{part.surface_treat_cost:,.2f}</b> |
                其他/工装费: <b>¥{part.extra_cost_rmb:,.2f}</b> |
                核算批次成本: <b class="total-hl">¥{part.batch_cost:,.2f}</b> (核算单件成本 ¥{part.unit_cost:,.2f})
              </div>
              {note_html}
            </section>
            """
        )

    equip_cards_html: List[str] = []
    for eq in result.rates.equipment_catalog:
        resolved_img = eq.resolve_image_path()
        img_tag = '<div class="equip-no-img">暂无设备实景图</div>'
        if resolved_img is not None:
            encoded = _encode_equipment_jpeg(resolved_img, (280, 210), quality=80)
            if encoded is not None:
                b64 = base64.b64encode(encoded[0]).decode("ascii")
                img_tag = (
                    f'<img src="data:image/jpeg;base64,{b64}" '
                    f'alt="{_esc(eq.code)} {_esc(eq.name)}" loading="lazy" />'
                )
        equip_cards_html.append(
            f"""
            <article class="equip-card">
              <div class="equip-thumb">{img_tag}</div>
              <div class="equip-meta">
                <div class="equip-code-row">
                  <span class="equip-code">{_esc(eq.code)}</span>
                  <span class="equip-rate">¥{eq.hourly_rate:,.1f}/h</span>
                </div>
                <div class="equip-name">{_esc(eq.name)}</div>
                <div class="equip-wc">所属工种：{_esc(eq.workcenter)}</div>
                <div class="equip-notes">{_esc(eq.notes or '—')}</div>
              </div>
            </article>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{_esc(result.project_name)} — 全部零件工艺过程卡汇总</title>
<style>
  body {{ font-family: "Microsoft YaHei", "PingFang SC", sans-serif; color: #1e293b; margin: 24px; background: #f8fafc; }}
  h1 {{ color: #0f172a; border-bottom: 3px solid #2563eb; padding-bottom: 8px; }}
  .summary-bar {{ background: #e2e8f0; padding: 12px 16px; border-radius: 6px; margin-bottom: 18px; font-size: 13px; }}
  .toc {{ background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 14px 20px; margin-bottom: 20px; }}
  .toc ul {{ columns: 3; font-size: 12px; line-height: 1.7; margin: 0; padding-left: 18px; }}
  .equip-gallery {{ background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 14px 18px; margin-bottom: 24px; }}
  .equip-gallery summary {{ cursor: pointer; font-size: 15px; font-weight: 700; color: #0f172a; list-style: none; display: flex; justify-content: space-between; align-items: center; }}
  .equip-gallery summary::-webkit-details-marker {{ display: none; }}
  .equip-gallery-hint {{ font-size: 12px; font-weight: 400; color: #64748b; }}
  .equip-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; margin-top: 12px; }}
  .equip-card {{ border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden; background: #f8fafc; display: flex; flex-direction: column; page-break-inside: avoid; }}
  .equip-thumb {{ height: 150px; background: #0f172a; display: flex; align-items: center; justify-content: center; overflow: hidden; }}
  .equip-thumb img {{ max-width: 100%; max-height: 100%; object-fit: contain; display: block; }}
  .equip-no-img {{ color: #94a3b8; font-size: 12px; }}
  .equip-meta {{ padding: 8px 10px; font-size: 12px; display: flex; flex-direction: column; gap: 3px; }}
  .equip-code-row {{ display: flex; justify-content: space-between; align-items: center; gap: 6px; }}
  .equip-code {{ font-weight: 700; color: #1e40af; font-size: 11.5px; }}
  .equip-rate {{ background: #dbeafe; color: #1d4ed8; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 11.5px; }}
  .equip-name {{ font-weight: 600; color: #0f172a; font-size: 12.5px; }}
  .equip-wc {{ color: #475569; font-size: 11.5px; }}
  .equip-notes {{ color: #64748b; font-size: 11px; line-height: 1.45; }}
  .card {{ background: #ffffff; border: 1px solid #94a3b8; border-radius: 6px; padding: 16px; margin-bottom: 20px; page-break-inside: avoid; }}
  .card-header {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 2px solid #1e293b; padding-bottom: 6px; margin-bottom: 10px; }}
  .card-header h2 {{ margin: 0; font-size: 16px; }}
  .badge {{ background: #dbeafe; color: #1e40af; padding: 3px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin-bottom: 10px; font-size: 12px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 5px 7px; text-align: left; }}
  th {{ background: #f1f5f9; font-weight: 600; }}
  .steps-table thead th {{ background: #1e293b; color: #ffffff; }}
  .sub-ht td {{ background: #fef9c3; }}
  .sub-sf td {{ background: #e0f2fe; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .center {{ text-align: center; }}
  .cost-strip {{ background: #f8fafc; border: 1px solid #e2e8f0; padding: 8px 12px; font-size: 12px; border-radius: 4px; }}
  .note-strip {{ background: #fef3c7; border: 1px solid #fcd34d; padding: 6px 10px; font-size: 12px; border-radius: 4px; margin-top: 6px; }}
  .total-hl {{ color: #1d4ed8; font-size: 13px; }}
  @media print {{
    body {{ background: #ffffff; margin: 10mm; }}
    .toc {{ page-break-after: always; }}
    .equip-gallery {{ page-break-after: always; }}
    .equip-grid {{ grid-template-columns: repeat(4, 1fr); gap: 8px; }}
    .equip-thumb {{ height: 110px; }}
    .card {{ page-break-after: always; border: 1px solid #334155; }}
  }}
</style>
</head>
<body>
  <h1>{_esc(result.project_name)} — 全部零件工艺过程卡汇总</h1>
  <div class="summary-bar">
    费率方案：<b>{_esc(result.rates.preset_name)}</b> |
    批量：<b>{batch_sets} 台/套</b> |
    零件种数：<b>{result.total_part_types} 种（共 {result.total_piece_count} 件）</b> |
    自制件核算总成本：<b>¥{result.self_made_cost:,.2f}</b> |
    复审进度：<b>{result.reviewed_part_count}/{result.total_part_types} 已复审</b> |
    生成日期：{_dt.date.today().isoformat()}
  </div>
  <div class="toc">
    <h3>工艺过程卡目录</h3>
    <ul>{''.join(toc_items)}</ul>
  </div>
  <details class="equip-gallery" open>
    <summary>
      <span>预置加工设备与机时标准图鉴（共 {len(result.rates.equipment_catalog)} 台）</span>
      <span class="equip-gallery-hint">点击展开/收起</span>
    </summary>
    <div class="equip-grid">
      {''.join(equip_cards_html)}
    </div>
  </details>
  {''.join(card_sections)}
</body>
</html>
"""


def export_process_cards(
    result: ProjectAnalysisResult,
    out_dir: str | Path,
) -> Tuple[List[Path], Path]:
    """Export per-part GB/T Markdown process cards and a printable multi-part HTML process book."""
    base_dir = Path(out_dir)
    cards_dir = base_dir / "工艺过程卡_Process_Cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    batch_sets = result.rates.batch_sets

    md_paths: List[Path] = []
    for part in result.parts:
        fname = f"{_sanitize_filename(part.safe_id)}_{_sanitize_filename(part.name)}_工艺过程卡.md"
        md_path = cards_dir / fname
        md_path.write_text(_render_part_markdown(part, batch_sets), encoding="utf-8")
        md_paths.append(md_path)

    html_book = base_dir / "Z25-20_全部零件工艺过程卡汇总.html"
    html_book.write_text(render_process_cards_html(result), encoding="utf-8")
    return md_paths, html_book


def export_customer_quote(
    result: ProjectAnalysisResult,
    out_html: str | Path,
    out_xlsx: str | Path,
) -> Tuple[Path, Path]:
    """Export polished customer-facing quotation sheet in both HTML and Excel formats."""
    html_path = Path(out_html)
    xlsx_path = Path(out_xlsx)
    html_path.parent.mkdir(parents=True, exist_ok=True)
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    batch_sets = result.rates.batch_sets
    today_str = _dt.date.today().isoformat()

    included_parts = [p for p in result.parts if p.included_in_cost]
    all_modules = sorted(
        {(p.module or "未分组零件").strip() or "未分组零件" for p in result.parts}
    )
    tot_mod_cnt = len(all_modules)

    # Per-module detailed totals for included parts:
    # (cnt, pcs, net_wt, hrs, mat_cost, proc_ht_sf_cost, subtotal)
    module_totals: Dict[str, Tuple[int, int, float, float, float, float, float]] = {}
    for p in included_parts:
        mod_name = (p.module or "未分组零件").strip() or "未分组零件"
        cnt, pcs, wt, hrs, mat_c, proc_c, amt = module_totals.get(
            mod_name, (0, 0, 0.0, 0.0, 0.0, 0.0, 0.0)
        )
        p_qty = p.qty * batch_sets
        module_totals[mod_name] = (
            cnt + 1,
            pcs + p_qty,
            wt + p.effective_weight_kg * p_qty,
            hrs + p.total_process_hours,
            mat_c + p.material_cost,
            proc_c + p.machining_cost + p.welding_cost + p.heat_treat_cost + p.surface_treat_cost,
            round(amt + p.batch_cost, 2),
        )
    inc_mod_cnt = len(module_totals)

    mod_rows_html = []
    for idx, (mod_name, (cnt, pcs, wt, hrs, mat_c, proc_c, amt)) in enumerate(
        sorted(module_totals.items()), start=1
    ):
        mod_rows_html.append(
            f"<tr><td class='center'>{idx}</td><td>{_esc(mod_name)}</td>"
            f"<td class='center'>{cnt} 种 / {pcs} 件</td>"
            f"<td class='num'>{wt:,.2f}</td>"
            f"<td class='num'>{hrs:,.1f}</td>"
            f"<td class='num'>¥{mat_c:,.2f}</td>"
            f"<td class='num'>¥{proc_c:,.2f}</td>"
            f"<td class='num'>¥{amt:,.2f}</td></tr>"
        )

    pur_rows_html = []
    for idx, item in enumerate(result.purchased_items, start=1):
        pur_rows_html.append(
            f"<tr><td class='center'>{idx}</td><td>{_esc(item.name)}</td><td>{_esc(item.spec)}</td>"
            f"<td class='center'>{item.qty * batch_sets}</td><td class='num'>¥{item.unit_price_rmb:,.2f}</td>"
            f"<td class='num'>¥{item.total_price_rmb * batch_sets:,.2f}</td></tr>"
        )

    vat_label = f"增值税 ({result.rates.vat_pct:.1f}%)" if result.rates.include_vat else "增值税（未税报价）"
    final_quote_title = "最终含税总报价" if result.rates.include_vat else "最终未税总报价"
    quote_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{_esc(result.project_name)} — 正式制造报价单</title>
<style>
  body {{ font-family: "Microsoft YaHei", "Segoe UI", sans-serif; color: #0f172a; margin: 28px auto; max-width: 980px; background: #ffffff; }}
  .hero {{ background: linear-gradient(135deg, #0f172a, #1e3a8a); color: #ffffff; padding: 24px 28px; border-radius: 8px; margin-bottom: 20px; }}
  .hero h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .hero-meta {{ font-size: 13px; opacity: 0.92; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 22px; }}
  .kpi {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 12px; background: #f8fafc; }}
  .kpi .lbl {{ font-size: 12px; color: #475569; }}
  .kpi .val {{ font-size: 19px; font-weight: 700; color: #1d4ed8; margin-top: 4px; }}
  h2 {{ font-size: 15px; border-left: 4px solid #2563eb; padding-left: 10px; margin: 20px 0 10px 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 16px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 7px 10px; }}
  th {{ background: #f1f5f9; font-weight: 600; text-align: left; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .center {{ text-align: center; }}
  .grand-row td {{ background: #dbeafe; font-weight: 700; font-size: 14px; color: #1e3a8a; }}
  .terms {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 14px 18px; font-size: 12.5px; line-height: 1.75; }}
</style>
</head>
<body>
  <div class="hero">
    <h1>{_esc(result.project_name)} — 设备制造商务报价单</h1>
    <div class="hero-meta">
      报价日期：{today_str} &nbsp;|&nbsp; 报价批量：{batch_sets} 台/套 &nbsp;|&nbsp;
      费率标准：{_esc(result.rates.preset_name)} &nbsp;|&nbsp;
      核算方案：{_esc(result.active_scheme_name)}（计入 {result.included_part_types}/{result.total_part_types} 种） &nbsp;|&nbsp;
      总制造工时：{result.total_hours:,.1f} h
    </div>
  </div>
  <div class="kpi-grid">
    <div class="kpi"><div class="lbl">{final_quote_title}</div><div class="val">¥{result.grand_total_quote:,.2f}</div></div>
    <div class="kpi"><div class="lbl">单台折合报价</div><div class="val">¥{result.unit_machine_quote:,.2f}</div></div>
    <div class="kpi"><div class="lbl">计入 BOM 组件</div><div class="val">{inc_mod_cnt} / {tot_mod_cnt} 个组件</div></div>
    <div class="kpi"><div class="lbl">自制/外购种数</div><div class="val">{result.included_part_types} / {len(result.purchased_items)} 项</div></div>
  </div>

  <h2>一、报价汇总表</h2>
  <table>
    <thead><tr><th>序号</th><th>报价分项</th><th>说明</th><th class="num">金额 (RMB)</th></tr></thead>
    <tbody>
      <tr><td class="center">1</td><td>自制件核算总成本</td><td>含原材料/焊辅、机加工、铆焊、外协热处理、表面处理及工装费（计入 {result.included_part_types}/{result.total_part_types} 种）</td><td class="num">¥{result.self_made_cost:,.2f}</td></tr>
      <tr><td class="center">2</td><td>整机机械总装、试车与涂装</td><td>整机装配调试 {result.final_assembly_hours:.1f} 工时</td><td class="num">¥{result.final_assembly_cost:,.2f}</td></tr>
      <tr><td class="center">3</td><td>外购机电与标准件配套</td><td>电机、减速机、轴承、电控箱及GB紧固件（{len(result.purchased_items)}项）</td><td class="num">¥{result.purchased_cost:,.2f}</td></tr>
      <tr><td class="center">4</td><td>直接制造成本小计</td><td>分项 1 + 2 + 3</td><td class="num"><b>¥{result.direct_cost_subtotal:,.2f}</b></td></tr>
      <tr><td class="center">5</td><td>制造管理费与企业利润</td><td>管理费 {result.rates.overhead_pct:.1f}% (¥{result.overhead_cost:,.2f}) + 利润 {result.rates.profit_pct:.1f}% (¥{result.profit_cost:,.2f})</td><td class="num">¥{result.overhead_cost + result.profit_cost:,.2f}</td></tr>
      <tr><td class="center">6</td><td>未税报价合计</td><td>不含增值税总额</td><td class="num"><b>¥{result.subtotal_excl_vat:,.2f}</b></td></tr>
      <tr><td class="center">7</td><td>{_esc(vat_label)}</td><td>{'开具增值税专用发票' if result.rates.include_vat else '如需开票另计增值税'}</td><td class="num">¥{result.vat_cost:,.2f}</td></tr>
      <tr class="grand-row"><td class="center">总计</td><td colspan="2">{final_quote_title}（{batch_sets} 台/套）</td><td class="num">¥{result.grand_total_quote:,.2f}</td></tr>
    </tbody>
  </table>

  <h2>二、BOM 组件打包报价明细</h2>
  <table>
    <thead><tr><th class="center">序号</th><th>BOM 组件名称</th><th class="center">计入种数 / 件数</th><th class="num">总净重(kg)</th><th class="num">总工时(h)</th><th class="num">材料费(RMB)</th><th class="num">加工/热表费(RMB)</th><th class="num">组件小计(RMB)</th></tr></thead>
    <tbody>{''.join(mod_rows_html)}</tbody>
  </table>

  <h2>三、外购件与标准件清单</h2>
  <table>
    <thead><tr><th class="center">序号</th><th>名称</th><th>规格型号</th><th class="center">批次数量</th><th class="num">单价 (RMB)</th><th class="num">小计 (RMB)</th></tr></thead>
    <tbody>{''.join(pur_rows_html)}</tbody>
  </table>

  <h2>四、商务条款与交货说明</h2>
  <div class="terms">
    1. <b>制造工时与交付</b>：本次计入方案总制造工时约 <b>{result.total_hours:,.1f} h</b>（含整机装配调试 {result.final_assembly_hours:.1f} h），具体交货期按合同排产及外购件到位周期双方书面确认。<br />
    2. <b>质量与检验标准</b>：机械加工按 GB/T 1804-m 级及图纸标注公差执行，关键导轨及齿轮件执行热处理与精磨工艺，出厂前进行整机空载连续试车检验。<br />
    3. <b>付款方式</b>：合同签订预付 30%，设备出厂验收合格付 60%，质保金 10%（质保期 12 个月）。<br />
    4. <b>报价有效期</b>：本报价单自签发之日起 30 日内有效（钢材与外购机电价格大幅波动时另行核定）。
  </div>
</body>
</html>
"""
    html_path.write_text(quote_html, encoding="utf-8")

    # --- 2. Customer Excel Quotation with Live Formulas ---
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "客户报价单"
    ws.merge_cells("A1:H1")
    ws["A1"] = f"{_safe_excel_text(result.project_name)} — 设备制造商务报价单"
    ws["A1"].font = _TITLE_FONT
    ws.row_dimensions[1].height = 28

    ws["A2"] = "报价日期"
    ws["B2"] = today_str
    ws["C2"] = "报价批量(台)"
    ws["D2"] = batch_sets
    ws["E2"] = f"总制造工时：{result.total_hours:,.1f} h"
    ws.merge_cells("A3:H3")
    ws["A3"] = _safe_excel_text(
        f"核算方案：{result.active_scheme_name}（计入 {result.included_part_types}/{result.total_part_types} 种）"
    )
    ws["A3"].font = _BOLD_FONT

    headers = ["序号", "报价分项", "明细说明", "数量/比例", "金额 (RMB)"]
    for c_idx, h_text in enumerate(headers, start=1):
        ws.cell(4, c_idx, h_text)
    _style_header_row(ws, 4, len(headers))

    q_rows = [
        (1, "自制件核算总成本", f"{result.included_part_types}/{result.total_part_types}种自制件（含材料、机加、铆焊、热处理、表面处理）", f"{result.total_piece_count} 件", result.self_made_cost),
        (2, "整机总装、调试与涂装", "机械装配、试车检验及防锈涂装", f"{result.final_assembly_hours:.1f} h", result.final_assembly_cost),
        (3, "外购机电与标准件配套", f"电机、减速机、轴承、电控箱及紧固件（{len(result.purchased_items)}项）", f"{batch_sets} 套", result.purchased_cost),
        ("小计", "直接制造成本小计", "第 1 + 2 + 3 项汇总", "", "=SUM(E5:E7)"),
        (4, "制造与管理费用", "按直接制造成本计提", f"{result.rates.overhead_pct:.1f}%", f"=E8*{result.rates.overhead_pct / 100.0:.4f}"),
        (5, "企业合理利润", "按直接成本+管理费计提", f"{result.rates.profit_pct:.1f}%", f"=(E8+E9)*{result.rates.profit_pct / 100.0:.4f}"),
        ("合计", "未税报价合计", "不含增值税总额", "", "=E8+E9+E10"),
        (
            6,
            "增值税" if result.rates.include_vat else "增值税（未含税）",
            "13% 增值税专票" if result.rates.include_vat else "未税报价",
            f"{result.rates.vat_pct:.1f}%" if result.rates.include_vat else "0%",
            f"=E11*{result.rates.vat_pct / 100.0:.4f}" if result.rates.include_vat else 0.0,
        ),
        ("总计", final_quote_title, f"单台折合 = E13/{batch_sets}", f"{batch_sets} 台/套", "=E11+E12"),
        ("单台", "单台设备报价", "总报价 ÷ 报价批量", "1 台", f"=E13/{batch_sets}"),
    ]
    for r_idx, row in enumerate(q_rows, start=5):
        for c_idx, val in enumerate(row, start=1):
            ws.cell(r_idx, c_idx, val)
        ws.cell(r_idx, 5).number_format = _RMB_FMT

    _style_data_range(ws, 5, 14, len(headers))
    for hl_r in (8, 11, 13):
        for c in range(1, len(headers) + 1):
            ws.cell(hl_r, c).fill = _ACCENT_FILL if hl_r == 13 else _TOTAL_FILL
            ws.cell(hl_r, c).font = _BOLD_FONT

    # Section 2: BOM 组件打包报价明细
    mod_title_row = 16
    ws.merge_cells(f"A{mod_title_row}:H{mod_title_row}")
    ws.cell(mod_title_row, 1, "二、BOM 组件打包报价明细").font = _BOLD_FONT
    ws.cell(mod_title_row, 1).fill = _ACCENT_FILL
    ws.row_dimensions[mod_title_row].height = 24

    mod_hdr_row = mod_title_row + 1
    mod_headers = [
        "序号",
        "BOM 组件名称",
        "计入种数 / 件数",
        "总净重(kg)",
        "总工时(h)",
        "材料费(RMB)",
        "加工/热表费(RMB)",
        "组件小计(RMB)",
    ]
    for c_idx, h_text in enumerate(mod_headers, start=1):
        ws.cell(mod_hdr_row, c_idx, h_text)
    _style_header_row(ws, mod_hdr_row, len(mod_headers))

    cur_mod_row = mod_hdr_row + 1
    for idx, (mod_name, (cnt, pcs, wt, hrs, mat_c, proc_c, amt)) in enumerate(
        sorted(module_totals.items()), start=1
    ):
        ws.cell(cur_mod_row, 1, idx).alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(cur_mod_row, 2, _safe_excel_text(mod_name))
        ws.cell(cur_mod_row, 3, f"{cnt} 种 / {pcs} 件").alignment = Alignment(
            horizontal="center", vertical="center"
        )
        ws.cell(cur_mod_row, 4, round(wt, 2)).number_format = _DEC2_FMT
        ws.cell(cur_mod_row, 5, round(hrs, 1)).number_format = _DEC1_FMT
        ws.cell(cur_mod_row, 6, round(mat_c, 2)).number_format = _RMB_FMT
        ws.cell(cur_mod_row, 7, round(proc_c, 2)).number_format = _RMB_FMT
        ws.cell(cur_mod_row, 8, round(amt, 2)).number_format = _RMB_FMT
        cur_mod_row += 1

    if module_totals:
        mod_last = cur_mod_row - 1
        _style_data_range(ws, mod_hdr_row + 1, mod_last, len(mod_headers))
        tot_r = cur_mod_row
        ws.cell(tot_r, 1, "合计")
        ws.cell(tot_r, 2, f"计入 {inc_mod_cnt} / {tot_mod_cnt} 个组件")
        ws.cell(tot_r, 3, f"{result.included_part_types} 种 / {result.total_piece_count} 件")
        ws.cell(tot_r, 4, f"=SUM(D{mod_hdr_row + 1}:D{mod_last})").number_format = _DEC2_FMT
        ws.cell(tot_r, 5, f"=SUM(E{mod_hdr_row + 1}:E{mod_last})").number_format = _DEC1_FMT
        ws.cell(tot_r, 6, f"=SUM(F{mod_hdr_row + 1}:F{mod_last})").number_format = _RMB_FMT
        ws.cell(tot_r, 7, f"=SUM(G{mod_hdr_row + 1}:G{mod_last})").number_format = _RMB_FMT
        ws.cell(tot_r, 8, f"=SUM(H{mod_hdr_row + 1}:H{mod_last})").number_format = _RMB_FMT
        _style_data_range(ws, tot_r, tot_r, len(mod_headers))
        for c in range(1, len(mod_headers) + 1):
            ws.cell(tot_r, c).fill = _TOTAL_FILL
            ws.cell(tot_r, c).font = _BOLD_FONT

    ws.freeze_panes = "A5"
    _auto_fit_columns(ws, max_w=50.0)
    wb.save(xlsx_path)

    return html_path, xlsx_path


# =============================================================================
# Single & Batch Per-Part Process Detail Export / Import + Printable A4 Cards
# =============================================================================

_MAX_IMPORT_FILE_BYTES = 25 * 1024 * 1024
_MAX_ZIP_ENTRIES = 500
_MAX_ZIP_ENTRY_BYTES = 10 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 64 * 1024 * 1024


def _step_to_export_dict(st: ProcessStep, rates: ShopRatesConfig) -> Dict[str, Any]:
    eff_rate = st.effective_rate(rates) if st.step_type == "inhouse" else 0.0
    return {
        "step_no": int(st.step_no),
        "name": st.name,
        "workcenter": st.workcenter,
        "equipment_code": st.equipment_code or "",
        "equipment": st.equipment,
        "description": st.description,
        "step_type": st.step_type,
        "setup_hours": round(float(st.setup_hours), 4),
        "run_hours_per_unit": round(float(st.run_hours_per_unit), 4),
        "total_hours": round(float(st.total_hours), 4),
        "hourly_rate_rmb_h": round(float(eff_rate), 2),
        "custom_rate_rmb_h": st.custom_rate_rmb_h,
        "fixed_cost_rmb": st.fixed_cost_rmb,
        "cost_rmb": round(float(st.cost_rmb), 2),
    }


def export_per_part_process_json(
    part: PartItem,
    rates: ShopRatesConfig,
    batch_sets: int,
    out_json: str | Path,
) -> Path:
    """Export one part's complete process steps and cost breakdown as lossless structured JSON."""
    out_path = Path(out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    safe_batch = max(1, int(batch_sets))
    total_qty = part.qty * safe_batch
    payload = {
        "format": "mfg_quote_part_process",
        "schema_version": "1.0",
        "exported_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "batch_sets": safe_batch,
        "part": {
            "drawing_no": part.drawing_no,
            "name": part.name,
            "module": part.module,
            "category": part.category,
            "material": part.material,
            "qty": part.qty,
            "total_qty": total_qty,
            "blank_spec": part.blank_spec,
            "nominal_weight_kg": round(part.nominal_weight_kg, 4),
            "effective_weight_kg": round(part.effective_weight_kg, 4),
            "blank_weight_kg": round(part.blank_weight_kg, 4),
            "blank_weight_overridden": bool(part.blank_weight_overridden),
            "material_unit_price": round(part.material_unit_price, 3),
            "material_price_overridden": bool(part.material_price_overridden),
            "roughness": part.roughness,
            "tolerances": part.tolerances,
            "heat_treatment": part.heat_treatment,
            "surface_finish": part.surface_finish,
            "review_status": part.review_status,
            "reviewer_note": part.reviewer_note,
        },
        "steps": [_step_to_export_dict(st, rates) for st in part.process_steps],
        "cost_breakdown": {
            "material_cost": round(part.material_cost, 2),
            "machining_cost": round(part.machining_cost, 2),
            "welding_cost": round(part.welding_cost, 2),
            "machining_and_welding_cost": round(part.machining_cost + part.welding_cost, 2),
            "heat_treat_cost": round(part.heat_treat_cost, 2),
            "heat_treat_overridden": bool(part.heat_treat_overridden),
            "surface_treat_cost": round(part.surface_treat_cost, 2),
            "surface_treat_overridden": bool(part.surface_treat_overridden),
            "extra_cost_rmb": round(part.extra_cost_rmb, 2),
            "total_hours": round(part.total_process_hours, 4),
            "blended_hourly_rate_rmb_h": _blended_hourly_rate(part),
            "unit_cost": round(part.unit_cost, 2),
            "batch_cost": round(part.batch_cost, 2),
        },
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def export_per_part_process_excel(
    part: PartItem,
    rates: ShopRatesConfig,
    batch_sets: int,
    out_xlsx: str | Path,
) -> Path:
    """Export one part's round-trip-editable process detail and cost breakdown Excel workbook."""
    out_path = Path(out_xlsx)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    safe_batch = max(1, int(batch_sets))
    total_qty = part.qty * safe_batch

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "工艺明细"

    ws.merge_cells("A1:L1")
    ws["A1"] = _safe_excel_text(f"机械加工工艺与成本明细卡 — {part.drawing_no} {part.name}")
    ws["A1"].font = _TITLE_FONT
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 28

    meta_rows = [
        ("图号", _safe_excel_text(part.drawing_no), "名称", _safe_excel_text(part.name), "材料", _safe_excel_text(part.material)),
        ("毛坯规格", _safe_excel_text(part.blank_spec), "净重(kg)", round(part.effective_weight_kg, 4), "毛坯重(kg)", round(part.blank_weight_kg, 4)),
        ("单台件数", part.qty, "批次件数", total_qty, "材料单价(元/kg)", round(part.material_unit_price, 3)),
        ("热处理", _safe_excel_text(part.heat_treatment or "无"), "表面处理", _safe_excel_text(part.surface_finish or "无"), "复审状态", _safe_excel_text(part.review_status)),
        ("粗糙度", _safe_excel_text(part.roughness), "公差要求", _safe_excel_text(part.tolerances or "GB/T 1804-m"), "复审备注", _safe_excel_text(part.reviewer_note)),
    ]
    for offset, row_tuple in enumerate(meta_rows, start=2):
        pairs = ((1, 2, row_tuple[0], row_tuple[1]), (5, 6, row_tuple[2], row_tuple[3]), (9, 10, row_tuple[4], row_tuple[5]))
        for k_col, v_col, key_lbl, val in pairs:
            k_cell = ws.cell(offset, k_col, key_lbl)
            k_cell.fill = _TOTAL_FILL
            k_cell.font = _BOLD_FONT
            k_cell.alignment = Alignment(horizontal="center", vertical="center")
            k_cell.border = _CELL_BORDER
            ws.merge_cells(start_row=offset, start_column=v_col, end_row=offset, end_column=v_col + 2)
            v_cell = ws.cell(offset, v_col, val)
            v_cell.font = _BODY_FONT
            v_cell.alignment = Alignment(horizontal="left", vertical="center")
            for cc in range(v_col, v_col + 3):
                ws.cell(offset, cc).border = _CELL_BORDER
        ws.row_dimensions[offset].height = 22

    # Blank separator row 7, Step Table Header row 8
    step_hdr_row = 8
    step_headers = [
        "工序号",
        "工序名称",
        "工种/工作中心",
        "设备编号",
        "加工设备",
        "工步说明",
        "准备工时(h)",
        "单件工时(h)",
        "合计工时(h)",
        "工单价(元/h)",
        "工时价(元)",
        "工序类型",
    ]
    for c_idx, h_text in enumerate(step_headers, start=1):
        ws.cell(step_hdr_row, c_idx, h_text)
    _style_header_row(ws, step_hdr_row, len(step_headers))

    cur_row = step_hdr_row + 1
    for st in part.process_steps:
        is_inhouse = st.step_type == "inhouse"
        eff_rate = round(st.effective_rate(rates), 2) if is_inhouse else 0.0
        ws.cell(cur_row, 1, int(st.step_no))
        ws.cell(cur_row, 2, _safe_excel_text(st.name))
        ws.cell(cur_row, 3, _safe_excel_text(st.workcenter))
        ws.cell(cur_row, 4, _safe_excel_text(st.equipment_code or "") if is_inhouse else "")
        ws.cell(cur_row, 5, _safe_excel_text(st.equipment))
        ws.cell(cur_row, 6, _safe_excel_text(st.description))
        ws.cell(cur_row, 7, round(st.setup_hours, 4) if is_inhouse else 0.0).number_format = _DEC3_FMT
        ws.cell(cur_row, 8, round(st.run_hours_per_unit, 4) if is_inhouse else 0.0).number_format = _DEC3_FMT
        ws.cell(cur_row, 9, f"=G{cur_row}+H{cur_row}*{total_qty}" if is_inhouse else 0.0).number_format = _DEC3_FMT
        ws.cell(cur_row, 10, eff_rate).number_format = _RMB_FMT
        ws.cell(cur_row, 11, f"=I{cur_row}*J{cur_row}" if is_inhouse else round(st.cost_rmb, 2)).number_format = _RMB_FMT
        ws.cell(cur_row, 12, st.step_type)

        if st.step_type == "subcontract_ht":
            for c in range(1, len(step_headers) + 1):
                ws.cell(cur_row, c).fill = _HT_STEP_FILL
        elif st.step_type == "subcontract_sf":
            for c in range(1, len(step_headers) + 1):
                ws.cell(cur_row, c).fill = _SF_STEP_FILL
        cur_row += 1

    last_step_row = cur_row - 1
    step_tot_row = cur_row
    ws.cell(step_tot_row, 1, "合计")
    if last_step_row >= step_hdr_row + 1:
        ws.cell(step_tot_row, 9, f"=SUM(I{step_hdr_row + 1}:I{last_step_row})").number_format = _DEC3_FMT
        ws.cell(step_tot_row, 11, f"=SUM(K{step_hdr_row + 1}:K{last_step_row})").number_format = _RMB_FMT
    _style_data_range(ws, step_hdr_row + 1, step_tot_row, len(step_headers))
    for c in range(1, len(step_headers) + 1):
        ws.cell(step_tot_row, c).fill = _TOTAL_FILL
        ws.cell(step_tot_row, c).font = _BOLD_FONT

    # Cost Breakdown Section
    cost_hdr_row = step_tot_row + 2
    ws.merge_cells(start_row=cost_hdr_row, start_column=1, end_row=cost_hdr_row, end_column=4)
    ws.cell(cost_hdr_row, 1, "成本汇总明细").font = _BOLD_FONT
    ws.cell(cost_hdr_row, 1).fill = _ACCENT_FILL
    _style_header_row(ws, cost_hdr_row + 1, 4)
    for c_idx, lbl in enumerate(("成本项目", "金额 / 数值", "单位", "说明"), start=1):
        ws.cell(cost_hdr_row + 1, c_idx, lbl)

    cost_rows = [
        ("材料与辅料成本", round(part.material_cost, 2), "元", f"毛重 {part.blank_weight_kg:.3f} kg x {total_qty} 件 x {part.material_unit_price:.2f} 元/kg"),
        ("加工工时价", round(part.machining_cost + part.welding_cost, 2), "元", f"机加工 {part.machining_cost:.2f} + 铆焊 {part.welding_cost:.2f}"),
        ("热处理成本", round(part.heat_treat_cost, 2), "元", _safe_excel_text(part.heat_treatment or "无")),
        ("表面处理成本", round(part.surface_treat_cost, 2), "元", _safe_excel_text(part.surface_finish or "无")),
        ("热/表处理合计", round(part.heat_treat_cost + part.surface_treat_cost, 2), "元", "外协热处理与表面处理小计"),
        ("其他/工装费", round(part.extra_cost_rmb, 2), "元", "附加费用或工装分摊"),
        ("工序总工时", round(part.total_process_hours, 4), "h", "仅自制工序工时合计"),
        ("综合工单价", _blended_hourly_rate(part), "元/h", "加工工时价 / 工序总工时"),
        ("单件总成本", round(part.unit_cost, 2), "元/件", f"小计总成本 / {total_qty} 件"),
        ("小计总成本", round(part.batch_cost, 2), "元", "材料 + 加工 + 热/表 + 其他"),
    ]
    for idx_c, (lbl, val, unit, note) in enumerate(cost_rows, start=cost_hdr_row + 2):
        ws.cell(idx_c, 1, lbl)
        v_cell = ws.cell(idx_c, 2, val)
        v_cell.number_format = _DEC3_FMT if unit == "h" else _RMB_FMT
        ws.cell(idx_c, 3, unit)
        ws.cell(idx_c, 4, note)
    end_cost_row = cost_hdr_row + 1 + len(cost_rows)
    _style_data_range(ws, cost_hdr_row + 2, end_cost_row, 4)
    for hl_row in (end_cost_row - 1, end_cost_row):
        for c in range(1, 5):
            ws.cell(hl_row, c).fill = _ACCENT_FILL if hl_row == end_cost_row else _TOTAL_FILL
            ws.cell(hl_row, c).font = _BOLD_FONT

    ws.freeze_panes = f"A{step_hdr_row + 1}"
    _auto_fit_columns(ws, max_w=48.0)
    wb.save(out_path)
    return out_path


def _parse_step_dict_strict(raw: Dict[str, Any], idx: int) -> Dict[str, Any]:
    raw_no = raw.get("step_no")
    if raw_no is None or str(raw_no).strip() == "":
        step_no = idx * 10
    else:
        step_no_f = _safe_non_neg_float(raw_no, f"第 {idx} 步工序号")
        step_no = max(1, int(round(step_no_f or idx * 10)))

    name = _unescape_excel_text(raw.get("name") or "").strip()
    if not name:
        raise ValueError(f"第 {idx} 步工序名称不能为空")

    wc = _unescape_excel_text(raw.get("workcenter") or "铣削/CNC").strip()
    step_type_raw = _unescape_excel_text(raw.get("step_type") or "").strip()
    if step_type_raw in ("inhouse", "subcontract_ht", "subcontract_sf"):
        step_type = step_type_raw
    elif wc == "外协热处理":
        step_type = "subcontract_ht"
    elif wc == "外协表面处理":
        step_type = "subcontract_sf"
    else:
        step_type = "inhouse"

    if wc not in ALL_STEP_WORKCENTERS:
        if step_type == "subcontract_ht":
            wc = "外协热处理"
        elif step_type == "subcontract_sf":
            wc = "外协表面处理"
        else:
            wc = "铣削/CNC"

    eq_code_raw = _unescape_excel_text(raw.get("equipment_code") or "").strip()
    eq_code: Optional[str] = eq_code_raw if (eq_code_raw and step_type == "inhouse") else None
    equipment = _unescape_excel_text(raw.get("equipment") or "").strip()
    description = _unescape_excel_text(raw.get("description") or "").strip()

    setup_h = _safe_non_neg_float(raw.get("setup_hours"), f"第 {idx} 步准备工时") or 0.0
    run_h = _safe_non_neg_float(raw.get("run_hours_per_unit"), f"第 {idx} 步单件工时") or 0.0
    total_h = _safe_non_neg_float(raw.get("total_hours"), f"第 {idx} 步合计工时") or 0.0
    custom_rate = _safe_non_neg_float(raw.get("custom_rate_rmb_h"), f"第 {idx} 步单步费率", allow_none=True)
    fixed_cost = _safe_non_neg_float(raw.get("fixed_cost_rmb"), f"第 {idx} 步固定外协费", allow_none=True)
    cost_rmb = _safe_non_neg_float(raw.get("cost_rmb"), f"第 {idx} 步工时价") or 0.0

    if step_type != "inhouse":
        setup_h = 0.0
        run_h = 0.0
        total_h = 0.0
        custom_rate = None
        if fixed_cost is None and cost_rmb > 0.0:
            fixed_cost = round(cost_rmb, 2)
    else:
        fixed_cost = None

    # Validate strictly via Pydantic model
    model = ProcessStep(
        step_no=step_no,
        name=name,
        workcenter=wc,
        equipment_code=eq_code,
        equipment=equipment,
        description=description,
        step_type=step_type,  # type: ignore[arg-type]
        setup_hours=round(setup_h, 4),
        run_hours_per_unit=round(run_h, 4),
        total_hours=round(total_h, 4),
        custom_rate_rmb_h=round(custom_rate, 2) if custom_rate is not None else None,
        fixed_cost_rmb=round(fixed_cost, 2) if fixed_cost is not None else None,
        cost_rmb=round(cost_rmb, 2),
    )
    return model.model_dump()


def _parse_per_part_json_bytes(data: bytes, source_label: str) -> Dict[str, Any]:
    if len(data) > _MAX_IMPORT_FILE_BYTES:
        raise ValueError(f"文件超出大小限制（>{_MAX_IMPORT_FILE_BYTES // (1024 * 1024)}MB）: {source_label}")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"JSON 解析失败 ({source_label}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"JSON 顶层必须是对象 ({source_label})")

    part_sec = raw.get("part") if isinstance(raw.get("part"), dict) else raw
    drawing_no = str(part_sec.get("drawing_no") or "").strip()
    if not drawing_no:
        raise ValueError(f"缺少有效的图号字段 drawing_no ({source_label})")

    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError(f"缺少有效的工序列表 steps ({source_label})")

    parsed_steps: List[Dict[str, Any]] = []
    step_hourly_rates: List[Optional[float]] = []
    for idx, entry in enumerate(raw_steps, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"第 {idx} 步工序格式无效 ({source_label})")
        parsed_steps.append(_parse_step_dict_strict(entry, idx))
        raw_rate = entry.get("hourly_rate_rmb_h")
        step_hourly_rates.append(
            _safe_non_neg_float(raw_rate, f"第 {idx} 步工单价", allow_none=True)
            if raw_rate is not None
            else None
        )

    cost_sec = raw.get("cost_breakdown") if isinstance(raw.get("cost_breakdown"), dict) else {}
    rev_status = str(part_sec.get("review_status") or "已调整").strip()
    if rev_status not in REVIEW_STATUS_OPTIONS:
        rev_status = "已调整"

    def _opt_bool(src: Dict[str, Any], key: str) -> Optional[bool]:
        return bool(src[key]) if key in src and isinstance(src[key], bool) else None

    return {
        "drawing_no": drawing_no,
        "name": str(part_sec.get("name") or "").strip(),
        "material": str(part_sec.get("material") or "").strip(),
        "review_status": rev_status,
        "reviewer_note": str(part_sec.get("reviewer_note") or "").strip(),
        "blank_weight_kg": _safe_non_neg_float(part_sec.get("blank_weight_kg"), "毛坯重", allow_none=True),
        "blank_weight_overridden": _opt_bool(part_sec, "blank_weight_overridden"),
        "material_unit_price": _safe_non_neg_float(part_sec.get("material_unit_price"), "材料单价", allow_none=True),
        "material_price_overridden": _opt_bool(part_sec, "material_price_overridden"),
        "heat_treat_cost": _safe_non_neg_float(cost_sec.get("heat_treat_cost"), "热处理成本", allow_none=True),
        "heat_treat_overridden": _opt_bool(cost_sec, "heat_treat_overridden"),
        "surface_treat_cost": _safe_non_neg_float(cost_sec.get("surface_treat_cost"), "表面处理成本", allow_none=True),
        "surface_treat_overridden": _opt_bool(cost_sec, "surface_treat_overridden"),
        "extra_cost_rmb": _safe_non_neg_float(cost_sec.get("extra_cost_rmb"), "其他/工装费", allow_none=True),
        "steps": parsed_steps,
        "step_hourly_rates": step_hourly_rates,
        "source_path": source_label,
    }


def _parse_per_part_xlsx_stream(stream: io.BytesIO | Path, source_label: str) -> Dict[str, Any]:
    wb = openpyxl.load_workbook(stream, data_only=True, read_only=True)
    try:
        ws = wb["工艺明细"] if "工艺明细" in wb.sheetnames else wb.active
        rows: List[Tuple[Any, ...]] = list(ws.iter_rows(values_only=True))
    finally:
        wb.close()

    if not rows:
        raise ValueError(f"Excel 工作表为空 ({source_label})")

    meta: Dict[str, Any] = {}
    step_hdr_idx: Optional[int] = None
    col_map: Dict[str, int] = {}

    for r_idx, row in enumerate(rows):
        cells = [_unescape_excel_text(v).strip() if isinstance(v, str) else v for v in row]
        row_strs = [str(c).strip() if c is not None else "" for c in cells]
        if "工序号" in row_strs and "工序名称" in row_strs:
            step_hdr_idx = r_idx
            for c_i, h in enumerate(row_strs):
                if h:
                    col_map[h] = c_i
            break
        # Parse key-value metadata pairs placed at (0,1), (4,5), (8,9) or adjacent cells
        for k_i in range(len(row_strs) - 1):
            key = row_strs[k_i].rstrip(":：")
            if key in (
                "图号", "名称", "材料", "净重(kg)", "毛坯重(kg)",
                "材料单价(元/kg)", "复审状态", "复审备注",
            ):
                val = cells[k_i + 1]
                if val is not None and str(val).strip() != "":
                    meta[key] = val

    drawing_no = str(meta.get("图号") or "").strip()
    if not drawing_no:
        raise ValueError(f"Excel 缺少有效的「图号」字段 ({source_label})")
    if step_hdr_idx is None:
        raise ValueError(f"Excel 缺少包含「工序号 / 工序名称」的工序表头 ({source_label})")

    def _cell(row_vals: Tuple[Any, ...], *names: str) -> Any:
        for nm in names:
            idx = col_map.get(nm)
            if idx is not None and idx < len(row_vals):
                return row_vals[idx]
        return None

    parsed_steps: List[Dict[str, Any]] = []
    step_hourly_rates: List[Optional[float]] = []
    cost_kv: Dict[str, Any] = {}
    in_cost_section = False

    for row in rows[step_hdr_idx + 1:]:
        first = str(row[0] if row and row[0] is not None else "").strip()
        if first in ("合计", "小计"):
            continue
        if first in ("成本汇总明细", "成本项目"):
            in_cost_section = True
            continue
        if in_cost_section:
            if first and len(row) >= 2:
                cost_kv[first.rstrip(":：")] = row[1]
            continue
        if not first and (len(row) < 2 or row[1] is None or not str(row[1]).strip()):
            continue

        raw_rate_cell = _cell(row, "单步覆写费率(元/h)", "工单价(元/h)", "机时费率(元/h)")
        step_raw = {
            "step_no": _cell(row, "工序号"),
            "name": _cell(row, "工序名称"),
            "workcenter": _cell(row, "工种/工作中心", "工种"),
            "equipment_code": _cell(row, "设备编号", "设备编码"),
            "equipment": _cell(row, "加工设备", "设备", "调用设备"),
            "description": _cell(row, "工步说明", "工艺内容与技术要求", "工序内容"),
            "step_type": _cell(row, "工序类型"),
            "setup_hours": _cell(row, "准备工时(h)", "准备(h)"),
            "run_hours_per_unit": _cell(row, "单件工时(h)", "单件(h)"),
            "total_hours": _cell(row, "合计工时(h)", "合计(h)"),
            "cost_rmb": _cell(row, "工时价(元)", "工序费用(元)"),
        }
        if not str(step_raw["name"] or "").strip():
            continue
        step_idx = len(parsed_steps) + 1
        parsed_steps.append(_parse_step_dict_strict(step_raw, step_idx))
        step_hourly_rates.append(
            _safe_non_neg_float(raw_rate_cell, f"第 {step_idx} 步工单价", allow_none=True)
            if raw_rate_cell is not None and str(raw_rate_cell).strip() != ""
            else None
        )

    if not parsed_steps:
        raise ValueError(f"Excel 中未解析到任何有效工序 ({source_label})")

    rev_status = str(meta.get("复审状态") or "已调整").strip()
    if rev_status not in REVIEW_STATUS_OPTIONS:
        rev_status = "已调整"

    return {
        "drawing_no": drawing_no,
        "name": str(meta.get("名称") or "").strip(),
        "material": str(meta.get("材料") or "").strip(),
        "review_status": rev_status,
        "reviewer_note": str(meta.get("复审备注") or "").strip(),
        "blank_weight_kg": _safe_non_neg_float(meta.get("毛坯重(kg)"), "毛坯重", allow_none=True),
        "blank_weight_overridden": None,
        "material_unit_price": _safe_non_neg_float(meta.get("材料单价(元/kg)"), "材料单价", allow_none=True),
        "material_price_overridden": None,
        "heat_treat_cost": _safe_non_neg_float(cost_kv.get("热处理成本"), "热处理成本", allow_none=True),
        "heat_treat_overridden": None,
        "surface_treat_cost": _safe_non_neg_float(cost_kv.get("表面处理成本"), "表面处理成本", allow_none=True),
        "surface_treat_overridden": None,
        "extra_cost_rmb": _safe_non_neg_float(cost_kv.get("其他/工装费"), "其他/工装费", allow_none=True),
        "steps": parsed_steps,
        "step_hourly_rates": step_hourly_rates,
        "source_path": source_label,
    }


def import_per_part_process_file(file_path: str | Path) -> Dict[str, Any]:
    """Parse and validate a single exported per-part process detail file (.xlsx or .json)."""
    p = Path(file_path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {p}")
    size = p.stat().st_size
    if size > _MAX_IMPORT_FILE_BYTES:
        raise ValueError(f"文件超出大小限制（>{_MAX_IMPORT_FILE_BYTES // (1024 * 1024)}MB）: {p.name}")
    ext = p.suffix.lower()
    if ext == ".json":
        return _parse_per_part_json_bytes(p.read_bytes(), str(p))
    if ext == ".xlsx":
        return _parse_per_part_xlsx_stream(p, str(p))
    raise ValueError(f"不支持的文件格式（仅支持 .xlsx / .json）: {p.name}")


def _validate_zip_member_path(info: zipfile.ZipInfo) -> str:
    """Block zip-slip, absolute paths, drive prefixes, and symlink entries."""
    raw_name = info.filename
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"ZIP 条目路径非法: {raw_name!r}")
    if (info.external_attr >> 16) & 0o170000 == 0o120000:
        raise ValueError(f"拒绝解压 ZIP 符号链接条目: {raw_name}")
    norm = raw_name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"拒绝绝对路径 ZIP 条目 (zip-slip): {raw_name}")
    parts = norm.split("/")
    if any(seg == ".." for seg in parts):
        raise ValueError(f"拒绝越界路径 ZIP 条目 (zip-slip): {raw_name}")
    return norm


def _resolve_optional_override(
    imported_val: Optional[float],
    explicit_flag: Optional[bool],
    baseline_val: Optional[float],
    tol: float,
    *,
    skip_zero_when_unflagged: bool = False,
) -> Optional[float]:
    if imported_val is None:
        return None
    if explicit_flag is True:
        return imported_val
    if explicit_flag is False:
        return None
    if baseline_val is not None:
        return imported_val if abs(imported_val - baseline_val) > tol else None
    if skip_zero_when_unflagged and imported_val == 0.0:
        return None
    return imported_val


def parsed_record_to_override(
    parsed: Dict[str, Any],
    rates: ShopRatesConfig,
    *,
    base_part: Optional[PartItem] = None,
) -> PartReviewOverride:
    """Convert a parsed per-part process dict into a validated PartReviewOverride.

    Validates equipment_code against rates, preserves custom_rate_rmb_h edits from Excel/JSON,
    and avoids freezing unmodified cost fields as manual overrides when flags or base_part match.
    """
    step_hourly_rates = parsed.get("step_hourly_rates") or []
    steps: List[ProcessStep] = []
    for idx, raw_st in enumerate(parsed["steps"]):
        st = ProcessStep.model_validate(raw_st)
        if st.step_type == "inhouse":
            eq = rates.get_equipment(st.equipment_code) if st.equipment_code else None
            if eq is not None:
                st.workcenter = eq.workcenter
                st.equipment = eq.name
                default_rate = eq.hourly_rate
            else:
                st.equipment_code = None
                default_rate = rates.get_workcenter(st.workcenter).hourly_rate
            if st.custom_rate_rmb_h is None and idx < len(step_hourly_rates):
                imported_rate = step_hourly_rates[idx]
                if imported_rate is not None and abs(imported_rate - default_rate) > 0.01:
                    st.custom_rate_rmb_h = round(imported_rate, 2)
        steps.append(st)

    status = str(parsed.get("review_status") or "已调整")
    if status not in REVIEW_STATUS_OPTIONS or status == "待复审":
        status = "已调整"

    blank_ov = _resolve_optional_override(
        parsed.get("blank_weight_kg"),
        parsed.get("blank_weight_overridden"),
        base_part.blank_weight_kg if base_part is not None else None,
        1e-4,
    )
    mat_price_ov = _resolve_optional_override(
        parsed.get("material_unit_price"),
        parsed.get("material_price_overridden"),
        base_part.material_unit_price if base_part is not None else None,
        1e-3,
    )
    ht_ov = _resolve_optional_override(
        parsed.get("heat_treat_cost"),
        parsed.get("heat_treat_overridden"),
        base_part.heat_treat_cost if base_part is not None else None,
        0.01,
        skip_zero_when_unflagged=True,
    )
    sf_ov = _resolve_optional_override(
        parsed.get("surface_treat_cost"),
        parsed.get("surface_treat_overridden"),
        base_part.surface_treat_cost if base_part is not None else None,
        0.01,
        skip_zero_when_unflagged=True,
    )

    return PartReviewOverride(
        review_status=status,  # type: ignore[arg-type]
        reviewer_note=str(parsed.get("reviewer_note") or "").strip(),
        custom_steps=steps,
        blank_weight_override_kg=blank_ov,
        material_price_override=mat_price_ov,
        heat_treat_cost_override=ht_ov,
        surface_treat_cost_override=sf_ov,
        extra_cost_rmb=float(parsed.get("extra_cost_rmb") or 0.0),
    )


def _parsed_record_to_override(
    parsed: Dict[str, Any],
    rates: ShopRatesConfig,
    *,
    base_part: Optional[PartItem] = None,
) -> PartReviewOverride:
    """Backward-compatible private alias for parsed_record_to_override."""
    return parsed_record_to_override(parsed, rates, base_part=base_part)


def import_batch_process_details(
    source: str | Path | Sequence[str | Path],
    parts: Sequence[PartItem],
    rates: ShopRatesConfig,
) -> Tuple[Dict[str, PartReviewOverride], Dict[str, Any]]:
    """Batch-import per-part .xlsx/.json files from a folder, safe .zip archive, or explicit file list."""
    by_norm: Dict[str, PartItem] = {}
    for p in parts:
        by_norm[_normalize_match_key(p.drawing_no)] = p
        by_norm[_normalize_match_key(p.safe_id)] = p

    overrides: Dict[str, PartReviewOverride] = {}
    updated_dnos: List[str] = []
    unmatched: List[str] = []
    errors: List[str] = []
    skipped = 0

    def _consume_parsed(parsed: Dict[str, Any], label: str) -> None:
        dno_norm = _normalize_match_key(parsed.get("drawing_no", ""))
        matched = by_norm.get(dno_norm)
        if matched is None:
            unmatched.append(label)
            return
        ov = parsed_record_to_override(parsed, rates, base_part=matched)
        overrides[matched.drawing_no] = ov
        if matched.drawing_no not in updated_dnos:
            updated_dnos.append(matched.drawing_no)

    if isinstance(source, (str, Path)):
        src_path = Path(source)
        if not src_path.exists():
            raise FileNotFoundError(f"批量导入来源不存在: {src_path}")
        if src_path.is_file() and src_path.suffix.lower() == ".zip":
            with zipfile.ZipFile(src_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > _MAX_ZIP_ENTRIES:
                    raise ValueError(f"ZIP 条目数超出安全上限（>{_MAX_ZIP_ENTRIES}）")
                total_bytes = 0
                for info in infos:
                    norm_name = _validate_zip_member_path(info)
                    if info.is_dir() or "__MACOSX/" in norm_name:
                        continue
                    ext = Path(norm_name).suffix.lower()
                    if ext not in (".xlsx", ".json"):
                        skipped += 1
                        continue
                    # Skip master/summary workbooks inside batch zips
                    base_name = Path(norm_name).name
                    if base_name in ("工艺与成本汇总总表.xlsx", "Z25-20_工艺成本与排程总表.xlsx", "Z25-20_客户报价单.xlsx"):
                        skipped += 1
                        continue
                    with zf.open(info, "r") as member_f:
                        data = member_f.read(_MAX_ZIP_ENTRY_BYTES + 1)
                    if len(data) > _MAX_ZIP_ENTRY_BYTES:
                        raise ValueError(f"ZIP 条目解压体积超限（>{_MAX_ZIP_ENTRY_BYTES // (1024 * 1024)}MB）: {norm_name}")
                    total_bytes += len(data)
                    if total_bytes > _MAX_ZIP_TOTAL_BYTES:
                        raise ValueError(f"ZIP 总解压体积超限（>{_MAX_ZIP_TOTAL_BYTES // (1024 * 1024)}MB）")
                    try:
                        if ext == ".json":
                            parsed = _parse_per_part_json_bytes(data, norm_name)
                        else:
                            parsed = _parse_per_part_xlsx_stream(io.BytesIO(data), norm_name)
                        _consume_parsed(parsed, norm_name)
                    except Exception as exc:
                        errors.append(f"{norm_name}: {exc}")
        elif src_path.is_dir():
            cand_files = sorted(
                p for p in src_path.rglob("*")
                if p.is_file() and p.suffix.lower() in (".xlsx", ".json")
            )
            for fpath in cand_files:
                if fpath.name in ("工艺与成本汇总总表.xlsx", "Z25-20_工艺成本与排程总表.xlsx", "Z25-20_客户报价单.xlsx"):
                    skipped += 1
                    continue
                try:
                    parsed = import_per_part_process_file(fpath)
                    _consume_parsed(parsed, fpath.name)
                except Exception as exc:
                    errors.append(f"{fpath.name}: {exc}")
        elif src_path.is_file():
            try:
                parsed = import_per_part_process_file(src_path)
                _consume_parsed(parsed, src_path.name)
            except Exception as exc:
                errors.append(f"{src_path.name}: {exc}")
        else:
            raise ValueError(f"不支持的批量导入来源: {src_path}")
    else:
        for raw_item in source:
            fpath = Path(raw_item)
            try:
                parsed = import_per_part_process_file(fpath)
                _consume_parsed(parsed, fpath.name)
            except Exception as exc:
                errors.append(f"{fpath.name}: {exc}")

    stats = {
        "matched_count": len(updated_dnos),
        "updated_drawing_nos": updated_dnos,
        "unmatched_files": unmatched,
        "errors": errors,
        "skipped_count": skipped,
    }
    return overrides, stats


# -----------------------------------------------------------------------------
# Printable A4 Landscape GB/T Process Card PDF (PyMuPDF, pure-Python headless)
# -----------------------------------------------------------------------------
_logger = logging.getLogger(__name__)

_CJK_FONT_CANDIDATES: Tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simkai.ttf",
)


def _resolve_pdf_cjk_font() -> Tuple[str, Optional[str]]:
    """Return (fontname, fontfile_or_None) for offline headless CJK rendering in PyMuPDF."""
    for cand in _CJK_FONT_CANDIDATES:
        if os.path.isfile(cand):
            return "cjk_sys", cand
    return "china-ss", None


def _pdf_char_width_ratio(ch: str) -> float:
    """Visual advance width relative to fontsize for mixed CJK/ASCII PDF text."""
    eaw = unicodedata.east_asian_width(ch)
    if eaw in ("W", "F", "A") or ord(ch) > 127:
        return 1.0
    if ch in ("M", "W", "m", "w"):
        return 0.95
    return 0.56


def _wrap_pdf_text(text: str, max_chars_equiv: float) -> List[str]:
    """Wrap mixed CJK/ASCII text conservatively for table cells (1.0 = 0.56 * fontsize)."""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not s:
        return [""]
    lines: List[str] = []
    for para in s.split("\n"):
        cur = ""
        cur_w = 0.0
        for ch in para:
            cw = _pdf_char_width_ratio(ch) / 0.56
            if cur and cur_w + cw > max_chars_equiv:
                lines.append(cur)
                cur = ch
                cur_w = cw
            else:
                cur += ch
                cur_w += cw
        lines.append(cur)
    return lines or [""]


def _truncate_pdf_text_to_box(
    text: str,
    width_pt: float,
    height_pt: float,
    fontsize: float,
    *,
    lineheight: float = 1.12,
    ellipsis: str = "...",
) -> str:
    """Collapse newlines and truncate `text` with `ellipsis` only if it exceeds box capacity."""
    s = str(text or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if not s:
        return ""
    if width_pt <= 0.0 or height_pt <= 0.0 or fontsize <= 0.0:
        return ellipsis
    lines_cap = max(1, int(math.floor(height_pt / (fontsize * lineheight))))
    line_w_ratio = max(1.0, width_pt / fontsize)
    capacity = line_w_ratio * lines_cap
    if sum(_pdf_char_width_ratio(ch) for ch in s) <= capacity:
        return s
    ellipsis_w = sum(_pdf_char_width_ratio(ch) for ch in ellipsis)
    budget = max(0.0, capacity - ellipsis_w)
    used = 0.0
    cut = 0
    for ch in s:
        cw = _pdf_char_width_ratio(ch)
        if used + cw > budget:
            break
        used += cw
        cut += 1
    return f"{s[:cut].rstrip()}{ellipsis}"


def _encode_part_thumbnail_png(part: PartItem, max_px: Tuple[int, int] = (420, 260)) -> Optional[bytes]:
    img_path_str = str(part.upright_image or part.blueprint_path or "").strip()
    if not img_path_str or "\x00" in img_path_str:
        return None
    p = Path(img_path_str)
    if not p.is_file():
        return None
    try:
        with Image.open(p) as raw_img:
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                rgb = bg
            else:
                rgb = img.convert("RGB")
        rgb.thumbnail(max_px, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="PNG")
        return buf.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return None


def export_printable_process_cards_pdf(
    result: ProjectAnalysisResult,
    out_pdf: str | Path,
    *,
    selected_drawing_nos: Optional[Sequence[str]] = None,
    include_costs: bool = True,
    include_thumbnail: bool = True,
) -> Path:
    """Export vector A4 Landscape GB/T printable process cards PDF (1 part per page)."""
    import pymupdf as fitz

    out_path = Path(out_pdf)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    parts = _filter_result_parts(result, selected_drawing_nos)
    batch_sets = result.rates.batch_sets
    today_str = _dt.date.today().isoformat()
    font_name, font_file = _resolve_pdf_cjk_font()

    page_w, page_h = 841.89, 595.28  # A4 landscape (pt)
    margin = 24.0
    content_x0 = margin + 4.0
    content_x1 = page_w - margin - 4.0
    content_w = content_x1 - content_x0

    dark = (0.08, 0.12, 0.18)
    border_c = (0.18, 0.24, 0.32)
    light_bg = (0.94, 0.96, 0.98)
    hdr_bg = (0.88, 0.91, 0.95)
    muted = (0.35, 0.40, 0.48)

    def _insert_text(
        page: Any,
        rect: Any,
        text: str,
        fontsize: float = 8.0,
        align: int = 0,
        color: Tuple[float, float, float] = dark,
        *,
        truncate_if_overflow: bool = False,
    ) -> float:
        s = str(text or "")
        rc = page.insert_textbox(
            rect,
            s,
            fontname=font_name,
            fontsize=fontsize,
            color=color,
            align=align,
        )
        if rc >= 0 or not s.strip():
            return float(rc)
        # Retry with tighter lineheight and progressively smaller fontsize down to 5.5pt
        # so overflowing non-empty text is not silently dropped by PyMuPDF.
        min_fs = min(fontsize, 5.5)
        fs = fontsize
        while True:
            rc = page.insert_textbox(
                rect,
                s,
                fontname=font_name,
                fontsize=fs,
                color=color,
                align=align,
                lineheight=1.12,
            )
            if rc >= 0:
                return float(rc)
            if fs <= min_fs:
                break
            fs = max(min_fs, round(fs - 0.3, 2))
        if truncate_if_overflow:
            ellipsis = "..."
            collapsed = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
            candidate = _truncate_pdf_text_to_box(
                s,
                float(rect.width),
                float(rect.height),
                fs,
                lineheight=1.12,
                ellipsis=ellipsis,
            )
            rc = page.insert_textbox(
                rect,
                candidate,
                fontname=font_name,
                fontsize=fs,
                color=color,
                align=align,
                lineheight=1.12,
            )
            if rc >= 0:
                return float(rc)
            # Width estimate can differ from real font metrics or line-break points;
            # shrink the collapsed prefix against PyMuPDF until it actually renders visible text.
            prefix = (
                candidate
                if candidate == collapsed
                else (candidate[: -len(ellipsis)] if candidate.endswith(ellipsis) else collapsed)
            )
            while prefix:
                prefix = prefix[:-1].rstrip()
                rc = page.insert_textbox(
                    rect,
                    f"{prefix}{ellipsis}",
                    fontname=font_name,
                    fontsize=fs,
                    color=color,
                    align=align,
                    lineheight=1.12,
                )
                if rc >= 0:
                    return float(rc)
        _logger.warning(
            "PDF textbox overflow even at fontsize=%.2f lineheight=1.12 (rc=%.2f, rect=%s, text_preview=%r)",
            fs,
            rc,
            rect,
            s[:60],
        )
        return float(rc)

    def _draw_frame_and_header(page: Any, part: PartItem, part_idx: int, total_parts: int, cont_label: str = "") -> float:
        if font_file:
            page.insert_font(fontname=font_name, fontfile=font_file)
        # Thick outer border + thin inner frame
        page.draw_rect(fitz.Rect(margin, margin, page_w - margin, page_h - margin), color=dark, width=1.6)
        page.draw_rect(fitz.Rect(margin + 3, margin + 3, page_w - margin - 3, page_h - margin - 3), color=border_c, width=0.6)

        y = margin + 10.0
        # Title bar
        title_txt = f"机械加工工艺过程卡{cont_label}"
        if not include_costs:
            title_txt += " (车间无金额版)"
        page.draw_rect(fitz.Rect(content_x0, y, content_x1, y + 30), color=border_c, fill=light_bg, width=0.8)
        _insert_text(page, fitz.Rect(content_x0 + 8, y + 4, content_x1 - 180, y + 28), title_txt, fontsize=15.0, align=1)
        _insert_text(
            page,
            fitz.Rect(content_x1 - 178, y + 7, content_x1 - 6, y + 26),
            f"第 {part_idx}/{total_parts} 项  |  {today_str}",
            fontsize=7.5,
            align=2,
            color=muted,
        )
        y += 34.0

        # Metadata grid + optional thumbnail box
        thumb_bytes = _encode_part_thumbnail_png(part) if include_thumbnail else None
        thumb_w = 135.0 if thumb_bytes else 0.0
        grid_x1 = content_x1 - (thumb_w + 4.0 if thumb_bytes else 0.0)
        grid_w = grid_x1 - content_x0
        row_h = 20.0
        total_qty = part.qty * batch_sets
        meta_rows = [
            [
                ("项目名称", result.project_name),
                ("图号", part.drawing_no),
                ("零件名称", part.name),
                ("复审状态", part.review_status),
            ],
            [
                ("材料牌号", part.material),
                ("毛坯规格", part.blank_spec),
                ("单台/批次件数", f"{part.qty} / {total_qty} 件"),
                ("单重/毛重", f"{part.effective_weight_kg:.3f} / {part.blank_weight_kg:.3f} kg"),
            ],
            [
                ("热处理要求", part.heat_treatment or "无"),
                ("表面处理", part.surface_finish or "无"),
                ("粗糙度/公差", f"{part.roughness} | {part.tolerances or 'GB/T 1804-m'}"),
                ("主要特征", part.features_summary or "-"),
            ],
        ]
        # 4 pairs per row -> weights: [label, val, label, val, label, val, label, val]
        col_ratios = [0.09, 0.16, 0.08, 0.22, 0.10, 0.13, 0.09, 0.13]
        for r_pairs in meta_rows:
            cx = content_x0
            pair_cells: List[Tuple[str, float, bool]] = []
            for idx_p, (k, v) in enumerate(r_pairs):
                pair_cells.append((k, grid_w * col_ratios[idx_p * 2], True))
                pair_cells.append((v, grid_w * col_ratios[idx_p * 2 + 1], False))
            for txt, cw, is_lbl in pair_cells:
                rect = fitz.Rect(cx, y, cx + cw, y + row_h)
                page.draw_rect(rect, color=border_c, fill=hdr_bg if is_lbl else None, width=0.5)
                _insert_text(
                    page,
                    fitz.Rect(cx + 3, y + 3.5, cx + cw - 3, y + row_h - 1),
                    str(txt or ""),
                    fontsize=7.0 if is_lbl else 7.2,
                    align=1 if is_lbl else 0,
                    color=dark,
                    truncate_if_overflow=not is_lbl,
                )
                cx += cw
            y += row_h

        if thumb_bytes:
            t_rect = fitz.Rect(grid_x1 + 4.0, y - row_h * len(meta_rows), content_x1, y)
            page.draw_rect(t_rect, color=border_c, fill=(1, 1, 1), width=0.6)
            page.insert_image(fitz.Rect(t_rect.x0 + 2, t_rect.y0 + 2, t_rect.x1 - 2, t_rect.y1 - 2), stream=thumb_bytes, keep_proportion=True)

        return y + 6.0

    def _draw_footer(page: Any) -> None:
        fy = page_h - margin - 34.0
        labels = ["编制", "校对", "审核", "批准", "检验员", "日期"]
        cw = content_w / len(labels)
        for i, lbl in enumerate(labels):
            x0 = content_x0 + i * cw
            page.draw_rect(fitz.Rect(x0, fy, x0 + cw, fy + 24.0), color=border_c, width=0.6)
            _insert_text(page, fitz.Rect(x0 + 4, fy + 6, x0 + 42, fy + 20), f"{lbl}:", fontsize=7.5, color=muted)

    # Column definitions for step table
    if include_costs:
        col_specs = [
            ("工序号", 0.050, 1),
            ("工序名称", 0.125, 0),
            ("工种", 0.085, 1),
            ("设备", 0.125, 0),
            ("工艺内容与技术要求", 0.255, 0),
            ("准备(h)", 0.062, 2),
            ("单件(h)", 0.062, 2),
            ("合计(h)", 0.066, 2),
            ("工单价\n(元/h)", 0.075, 2),
            ("工时价\n(元)", 0.095, 2),
        ]
    else:
        col_specs = [
            ("工序号", 0.058, 1),
            ("工序名称", 0.145, 0),
            ("工种", 0.095, 1),
            ("设备", 0.145, 0),
            ("工艺内容与技术要求", 0.347, 0),
            ("准备(h)", 0.070, 2),
            ("单件(h)", 0.070, 2),
            ("合计(h)", 0.070, 2),
        ]

    doc = fitz.open()
    try:
        if not parts:
            page = doc.new_page(width=page_w, height=page_h)
            if font_file:
                page.insert_font(fontname=font_name, fontfile=font_file)
            page.draw_rect(fitz.Rect(margin, margin, page_w - margin, page_h - margin), color=dark, width=1.4)
            _insert_text(
                page,
                fitz.Rect(content_x0, page_h / 2 - 20, content_x1, page_h / 2 + 20),
                "暂无可导出的已分析零件工艺卡",
                fontsize=14.0,
                align=1,
            )
            _draw_footer(page)
        else:
            footer_top = page_h - margin - 40.0
            summary_h = 26.0
            hdr_h = 24.0
            for p_idx, part in enumerate(parts, start=1):
                page = doc.new_page(width=page_w, height=page_h)
                y = _draw_frame_and_header(page, part, p_idx, len(parts))

                def _draw_step_hdr(pg: Any, yy: float) -> float:
                    cx = content_x0
                    for h_txt, ratio, _al in col_specs:
                        cw = content_w * ratio
                        pg.draw_rect(fitz.Rect(cx, yy, cx + cw, yy + hdr_h), color=border_c, fill=hdr_bg, width=0.6)
                        _insert_text(pg, fitz.Rect(cx + 2, yy + 2.5, cx + cw - 2, yy + hdr_h - 1), h_txt, fontsize=6.8, align=1)
                        cx += cw
                    return yy + hdr_h

                y = _draw_step_hdr(page, y)
                header_bottom = y
                step_fontsize = 6.9
                # msyh.ttc natural line height is ~1.32 * fontsize (~9.11pt at 6.9pt);
                # 10.5pt/line leaves margin for PyMuPDF wrapping and ascender/descender padding.
                line_h_est = max(10.5, step_fontsize * 1.45)

                for st in part.process_steps:
                    is_inhouse = st.step_type == "inhouse"
                    eff_rate = st.effective_rate(result.rates) if is_inhouse else 0.0
                    vals = [
                        str(st.step_no),
                        st.name,
                        st.workcenter,
                        _format_card_equipment(st),
                        st.description,
                        f"{st.setup_hours:.2f}" if is_inhouse else "-",
                        f"{st.run_hours_per_unit:.2f}" if is_inhouse else "-",
                        f"{st.total_hours:.2f}" if is_inhouse else "-",
                    ]
                    if include_costs:
                        vals.append(f"{eff_rate:.2f}" if is_inhouse else "外协")
                        vals.append(f"{st.cost_rmb:,.2f}")

                    max_lines = 1
                    for v_idx, txt in enumerate(vals):
                        cw = content_w * col_specs[v_idx][1]
                        cap = max(4.0, (cw - 6.0) / (step_fontsize * 0.56))
                        max_lines = max(max_lines, len(_wrap_pdf_text(txt, cap)))
                    max_row_h = max(68.0, footer_top - header_bottom - summary_h - 4.0)
                    row_h = max(22.0, min(max_row_h, 9.0 + max_lines * line_h_est))

                    if y + row_h + summary_h > footer_top:
                        _draw_footer(page)
                        page = doc.new_page(width=page_w, height=page_h)
                        y = _draw_frame_and_header(page, part, p_idx, len(parts), cont_label=" (续页)")
                        y = _draw_step_hdr(page, y)
                        header_bottom = y

                    row_fill = (
                        (0.996, 0.976, 0.765)
                        if st.step_type == "subcontract_ht"
                        else ((0.878, 0.949, 0.996) if st.step_type == "subcontract_sf" else None)
                    )
                    cx = content_x0
                    for v_idx, txt in enumerate(vals):
                        cw = content_w * col_specs[v_idx][1]
                        align = col_specs[v_idx][2]
                        page.draw_rect(fitz.Rect(cx, y, cx + cw, y + row_h), color=border_c, fill=row_fill, width=0.5)
                        _insert_text(
                            page,
                            fitz.Rect(cx + 3, y + 3.0, cx + cw - 3, y + row_h - 2.0),
                            txt,
                            fontsize=step_fontsize,
                            align=align,
                        )
                        cx += cw
                    y += row_h

                # Summary row
                page.draw_rect(fitz.Rect(content_x0, y, content_x1, y + summary_h), color=border_c, fill=light_bg, width=0.8)
                if include_costs:
                    sum_txt = (
                        f"工序总工时: {part.total_process_hours:.2f} h   |   "
                        f"综合工单价: ¥{_blended_hourly_rate(part):,.2f}/h   |   "
                        f"材料成本: ¥{part.material_cost:,.2f}   |   "
                        f"加工工时价: ¥{part.machining_cost + part.welding_cost:,.2f}   |   "
                        f"热/表处理: ¥{part.heat_treat_cost + part.surface_treat_cost:,.2f}   |   "
                        f"单件总成本: ¥{part.unit_cost:,.2f}   |   "
                        f"小计总成本: ¥{part.batch_cost:,.2f}"
                    )
                else:
                    sum_txt = (
                        f"工序合计: {len(part.process_steps)} 道   |   "
                        f"工序总工时: {part.total_process_hours:.2f} h   |   "
                        f"注: 本卡为车间无金额打印版"
                    )
                _insert_text(
                    page,
                    fitz.Rect(content_x0 + 6, y + 6.5, content_x1 - 6, y + summary_h - 2),
                    sum_txt,
                    fontsize=7.6,
                    align=0,
                )
                if part.reviewer_note:
                    note_y = y + summary_h + 4.0
                    if note_y + 18.0 <= footer_top:
                        _insert_text(
                            page,
                            fitz.Rect(content_x0 + 4, note_y, content_x1 - 4, note_y + 18.0),
                            f"工艺/复审备注: {part.reviewer_note}",
                            fontsize=7.2,
                            color=muted,
                        )
                _draw_footer(page)

        doc.save(str(out_path), deflate=True)
    finally:
        doc.close()
    return out_path


def export_printable_process_cards_html(
    result: ProjectAnalysisResult,
    out_html: str | Path,
    *,
    selected_drawing_nos: Optional[Sequence[str]] = None,
    include_costs: bool = True,
) -> Path:
    """Export A4 landscape print-ready GB/T process cards HTML with non-printing toolbar."""
    out_path = Path(out_html)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    parts = _filter_result_parts(result, selected_drawing_nos)
    batch_sets = result.rates.batch_sets
    today_str = _dt.date.today().isoformat()

    cards_html: List[str] = []
    for idx, part in enumerate(parts, start=1):
        total_qty = part.qty * batch_sets
        step_rows: List[str] = []
        for st in part.process_steps:
            is_inhouse = st.step_type == "inhouse"
            eff_rate = st.effective_rate(result.rates) if is_inhouse else 0.0
            row_cls = (
                " class='sub-ht'"
                if st.step_type == "subcontract_ht"
                else (" class='sub-sf'" if st.step_type == "subcontract_sf" else "")
            )
            cost_cells = ""
            if include_costs:
                rate_str = f"{eff_rate:,.2f}" if is_inhouse else "外协"
                cost_cells = (
                    f"<td class='num cost-col'>{rate_str}</td>"
                    f"<td class='num cost-col'>{st.cost_rmb:,.2f}</td>"
                )
            step_rows.append(
                f"<tr{row_cls}>"
                f"<td class='center'>{st.step_no}</td>"
                f"<td>{_esc(st.name)}</td>"
                f"<td class='center'>{_esc(st.workcenter)}</td>"
                f"<td>{_esc(_format_card_equipment(st))}</td>"
                f"<td>{_esc(st.description)}</td>"
                f"<td class='num'>{(f'{st.setup_hours:.2f}' if is_inhouse else '-')}</td>"
                f"<td class='num'>{(f'{st.run_hours_per_unit:.2f}' if is_inhouse else '-')}</td>"
                f"<td class='num'>{(f'{st.total_hours:.2f}' if is_inhouse else '-')}</td>"
                f"{cost_cells}"
                "</tr>"
            )

        cost_ths = (
            "<th class='cost-col'>工单价(元/h)</th><th class='cost-col'>工时价(元)</th>"
            if include_costs
            else ""
        )
        if include_costs:
            summary_block = (
                f"<div class='summary-strip'>"
                f"<span>工序总工时：<b>{part.total_process_hours:.2f} h</b></span>"
                f"<span class='cost-col'>综合工单价：<b>¥{_blended_hourly_rate(part):,.2f}/h</b></span>"
                f"<span class='cost-col'>材料成本：<b>¥{part.material_cost:,.2f}</b></span>"
                f"<span class='cost-col'>加工工时价：<b>¥{part.machining_cost + part.welding_cost:,.2f}</b></span>"
                f"<span class='cost-col'>热/表处理：<b>¥{part.heat_treat_cost + part.surface_treat_cost:,.2f}</b></span>"
                f"<span class='cost-col'>单件总成本：<b>¥{part.unit_cost:,.2f}</b></span>"
                f"<span class='cost-col'>小计总成本：<b>¥{part.batch_cost:,.2f}</b></span>"
                f"</div>"
            )
        else:
            summary_block = (
                f"<div class='summary-strip'>"
                f"<span>工序合计：<b>{len(part.process_steps)} 道</b></span>"
                f"<span>工序总工时：<b>{part.total_process_hours:.2f} h</b></span>"
                f"<span>说明：<b>车间无金额打印版</b></span>"
                f"</div>"
            )

        note_div = (
            f"<div class='note-line'>工艺/复审备注：{_esc(part.reviewer_note)}</div>"
            if part.reviewer_note
            else ""
        )
        title_suffix = "" if include_costs else "（车间无金额版）"
        cards_html.append(
            f"""
            <section class="card-sheet">
              <div class="outer-frame">
                <div class="title-bar">
                  <div class="title-main">机械加工工艺过程卡{_esc(title_suffix)}</div>
                  <div class="title-meta">第 {idx}/{len(parts)} 项 | {today_str}</div>
                </div>
                <table class="meta-grid">
                  <tr>
                    <th>项目名称</th><td>{_esc(result.project_name)}</td>
                    <th>图号</th><td><b>{_esc(part.drawing_no)}</b></td>
                    <th>零件名称</th><td><b>{_esc(part.name)}</b></td>
                    <th>复审状态</th><td>{_esc(part.review_status)}</td>
                  </tr>
                  <tr>
                    <th>材料牌号</th><td>{_esc(part.material)}</td>
                    <th>毛坯规格</th><td>{_esc(part.blank_spec)}</td>
                    <th>单台/批次件数</th><td>{part.qty} / {total_qty} 件</td>
                    <th>单重/毛重</th><td>{part.effective_weight_kg:.3f} / {part.blank_weight_kg:.3f} kg</td>
                  </tr>
                  <tr>
                    <th>热处理要求</th><td>{_esc(part.heat_treatment or '无')}</td>
                    <th>表面处理</th><td>{_esc(part.surface_finish or '无')}</td>
                    <th>粗糙度/公差</th><td>{_esc(part.roughness)} | {_esc(part.tolerances or 'GB/T 1804-m')}</td>
                    <th>主要特征</th><td>{_esc((part.features_summary or '-')[:40])}</td>
                  </tr>
                </table>
                <table class="steps-grid">
                  <thead>
                    <tr>
                      <th>工序号</th><th>工序名称</th><th>工种</th><th>设备</th><th>工艺内容与技术要求</th>
                      <th>准备(h)</th><th>单件(h)</th><th>合计(h)</th>{cost_ths}
                    </tr>
                  </thead>
                  <tbody>
                    {''.join(step_rows)}
                  </tbody>
                </table>
                {summary_block}
                {note_div}
                <table class="signoff-grid">
                  <tr>
                    <td>编制：</td><td>校对：</td><td>审核：</td><td>批准：</td><td>检验员：</td><td>日期：</td>
                  </tr>
                </table>
              </div>
            </section>
            """
        )

    toggle_btn_html = (
        '<button type="button" onclick="document.body.classList.toggle(\'hide-costs\')">切换：含金额报价 / 车间无金额打印版</button>'
        if include_costs
        else '<span class="toolbar-note">当前为车间无金额打印版（源文件不含金额字段）</span>'
    )
    body_cls = "" if include_costs else "no-costs"

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{_esc(result.project_name)} — 供打印机械加工工艺过程卡</title>
<style>
  @page {{ size: A4 landscape; margin: 10mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: "Microsoft YaHei", "SimSun", sans-serif;
    color: #0f172a;
    background: #e2e8f0;
    margin: 0;
    padding: 12px;
    font-size: 11px;
  }}
  .toolbar {{
    background: #1e293b;
    color: #f8fafc;
    padding: 8px 14px;
    margin-bottom: 12px;
    display: flex;
    gap: 10px;
    align-items: center;
    border-radius: 4px;
  }}
  .toolbar button {{
    background: #ffffff;
    color: #0f172a;
    border: 1px solid #94a3b8;
    padding: 5px 12px;
    cursor: pointer;
    font-size: 12px;
    border-radius: 3px;
  }}
  .toolbar-note {{ font-size: 12px; color: #cbd5e1; }}
  .card-sheet {{
    background: #ffffff;
    width: 277mm;
    min-height: 185mm;
    margin: 0 auto 14px auto;
    padding: 3mm;
    page-break-after: always;
    break-after: page;
  }}
  .card-sheet:last-of-type {{ page-break-after: auto; break-after: auto; }}
  .outer-frame {{
    border: 2px solid #0f172a;
    padding: 4px;
    min-height: 179mm;
    display: flex;
    flex-direction: column;
  }}
  .title-bar {{
    border: 1px solid #0f172a;
    padding: 6px 10px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 4px;
    background: #f8fafc;
  }}
  .title-main {{ font-size: 18px; font-weight: 700; letter-spacing: 2px; }}
  .title-meta {{ font-size: 11px; color: #334155; }}
  table {{ width: 100%; border-collapse: collapse; margin-bottom: 4px; }}
  th, td {{ border: 1px solid #334155; padding: 4px 6px; vertical-align: middle; }}
  .meta-grid th {{ background: #f1f5f9; font-weight: 600; text-align: center; white-space: nowrap; font-size: 10.5px; }}
  .steps-grid thead th {{ background: #e2e8f0; color: #0f172a; text-align: center; font-weight: 700; font-size: 10.5px; }}
  .sub-ht td {{ background: #fefce8; }}
  .sub-sf td {{ background: #f0f9ff; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .center {{ text-align: center; white-space: nowrap; }}
  .summary-strip {{
    border: 1px solid #334155;
    padding: 6px 8px;
    background: #f8fafc;
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    font-size: 11px;
    margin-bottom: 4px;
  }}
  .note-line {{ font-size: 10.5px; color: #334155; padding: 2px 4px 6px 4px; }}
  .signoff-grid {{ margin-top: auto; }}
  .signoff-grid td {{ height: 28px; font-size: 11px; color: #334155; width: 16.66%; }}
  body.hide-costs .cost-col {{ display: none; }}
  @media print {{
    body {{ background: #ffffff; padding: 0; }}
    .no-print {{ display: none !important; }}
    .card-sheet {{ width: auto; min-height: 0; margin: 0; padding: 0; }}
    .outer-frame {{ min-height: 184mm; }}
  }}
</style>
</head>
<body class="{body_cls}">
  <div class="toolbar no-print">
    <button type="button" onclick="window.print()">直接打印 (Ctrl+P)</button>
    {toggle_btn_html}
    <span class="toolbar-note">共 {len(parts)} 项零件（A4 横向，每件独立一页）</span>
  </div>
  {''.join(cards_html)}
</body>
</html>
"""
    out_path.write_text(html_doc, encoding="utf-8")
    return out_path


def _unique_safe_stem(part: PartItem, used: set[str]) -> str:
    base = f"{_sanitize_filename(part.drawing_no)}_{_sanitize_filename(part.name)}"
    cand = base
    idx = 2
    while cand in used:
        cand = f"{base}_{idx}"
        idx += 1
    used.add(cand)
    return cand


def _build_subset_result(
    result: ProjectAnalysisResult,
    parts: Sequence[PartItem],
) -> ProjectAnalysisResult:
    """Re-aggregate ProjectAnalysisResult totals, schedule, and audit findings for an exported subset."""
    sub_parts = [p.model_copy(deep=True) for p in parts]
    sub_included = [p for p in sub_parts if p.included_in_cost]
    rates = result.rates
    batch_sets = rates.batch_sets
    sub_dnos = {p.drawing_no for p in sub_parts}
    sub_findings = [f for f in result.audit_findings if f.drawing_no in sub_dnos]
    wc_loads, stages, bottleneck, work_days, cal_days = build_production_schedule(
        sub_included, [], rates
    )

    leaf_parts = [p for p in sub_included if not p.is_weldment_parent]
    total_net_weight = round(sum(p.effective_weight_kg * p.qty for p in leaf_parts), 2)
    total_blank_weight = round(sum(p.blank_weight_kg * p.qty for p in leaf_parts), 2)

    total_mat_cost = round(sum(p.material_cost for p in sub_included), 2)
    total_mach_cost = round(sum(p.machining_cost for p in sub_included), 2)
    total_weld_cost = round(sum(p.welding_cost for p in sub_included), 2)
    total_ht_cost = round(sum(p.heat_treat_cost for p in sub_included), 2)
    total_sf_cost = round(sum(p.surface_treat_cost for p in sub_included), 2)
    total_extra_cost = round(sum(p.extra_cost_rmb for p in sub_included), 2)
    self_made_cost = round(sum(p.batch_cost for p in sub_included), 2)
    total_hours = round(sum(w.total_hours for w in wc_loads), 2)
    orig_reported = round(sum((p.orig_total_cost or 0.0) for p in sub_included) * batch_sets, 2)

    direct_subtotal = self_made_cost
    overhead_cost = round(direct_subtotal * (rates.overhead_pct / 100.0), 2)
    profit_cost = round((direct_subtotal + overhead_cost) * (rates.profit_pct / 100.0), 2)
    subtotal_excl_vat = round(direct_subtotal + overhead_cost + profit_cost, 2)
    vat_cost = round(subtotal_excl_vat * (rates.vat_pct / 100.0), 2) if rates.include_vat else 0.0
    grand_total = round(subtotal_excl_vat + vat_cost, 2)
    unit_machine_quote = round(grand_total / batch_sets, 2)

    return result.model_copy(
        update={
            "parts": sub_parts,
            "purchased_items": [],
            "audit_findings": sub_findings,
            "workcenter_loads": wc_loads,
            "schedule_stages": stages,
            "total_part_types": len(sub_parts),
            "included_part_types": len(sub_included),
            "excluded_part_types": len(sub_parts) - len(sub_included),
            "total_piece_count": sum(p.qty for p in sub_included) * batch_sets,
            "specs_verified_count": sum(1 for p in sub_parts if p.has_json_spec),
            "reviewed_part_count": sum(1 for p in sub_parts if p.review_status == "已复审"),
            "adjusted_part_count": sum(1 for p in sub_parts if p.review_status == "已调整"),
            "flagged_part_count": sum(1 for p in sub_parts if p.review_status == "存疑待核"),
            "total_net_weight_kg": total_net_weight,
            "total_blank_weight_kg": total_blank_weight,
            "total_hours": total_hours,
            "total_material_cost": total_mat_cost,
            "total_machining_cost": total_mach_cost,
            "total_welding_cost": total_weld_cost,
            "total_heat_treat_cost": total_ht_cost,
            "total_surface_treat_cost": total_sf_cost,
            "total_extra_cost": total_extra_cost,
            "self_made_cost": self_made_cost,
            "final_assembly_hours": 0.0,
            "final_assembly_cost": 0.0,
            "purchased_cost": 0.0,
            "direct_cost_subtotal": direct_subtotal,
            "overhead_cost": overhead_cost,
            "profit_cost": profit_cost,
            "subtotal_excl_vat": subtotal_excl_vat,
            "vat_cost": vat_cost,
            "grand_total_quote": grand_total,
            "unit_machine_quote": unit_machine_quote,
            "orig_bom_reported_total": orig_reported,
            "orig_bom_diff": round(self_made_cost - orig_reported, 2),
            "audit_total_financial_impact": round(sum(f.financial_impact_rmb for f in sub_findings), 2),
            "bottleneck_workcenter": bottleneck,
            "total_working_days": work_days,
            "total_calendar_days": cal_days,
        }
    )


def export_batch_part_process_details(
    result: ProjectAnalysisResult,
    target_path: str | Path,
    *,
    selected_drawing_nos: Optional[Sequence[str]] = None,
    as_zip: bool = False,
    include_printable_pdf: bool = True,
    include_printable_html: bool = True,
    include_master_xlsx: bool = True,
    include_costs: bool = True,
) -> Dict[str, Any]:
    """Batch-export per-part Excel details, printable A4 PDF/HTML process cards, and master workbook."""
    parts = _filter_result_parts(result, selected_drawing_nos)
    target = Path(target_path)
    if as_zip and target.suffix.lower() != ".zip":
        target = target.with_suffix(".zip")

    def _populate_dir(base_dir: Path) -> Dict[str, Any]:
        details_dir = base_dir / "逐件工艺明细"
        details_dir.mkdir(parents=True, exist_ok=True)
        excel_files: List[str] = []
        pdf_files: List[str] = []
        used_stems: set[str] = set()

        cards_dir: Optional[Path] = None
        if include_printable_pdf or include_printable_html:
            cards_dir = base_dir / "供打印工艺卡"
            cards_dir.mkdir(parents=True, exist_ok=True)

        for part in parts:
            stem = _unique_safe_stem(part, used_stems)
            xlsx_p = export_per_part_process_excel(
                part, result.rates, result.rates.batch_sets, details_dir / f"{stem}_工艺明细.xlsx"
            )
            excel_files.append(str(xlsx_p))
            if include_printable_pdf and cards_dir is not None:
                pdf_p = export_printable_process_cards_pdf(
                    result,
                    cards_dir / f"{stem}_工艺卡.pdf",
                    selected_drawing_nos=[part.drawing_no],
                    include_costs=include_costs,
                )
                pdf_files.append(str(pdf_p))

        combined_pdf: Optional[str] = None
        combined_html: Optional[str] = None
        if include_printable_pdf and cards_dir is not None:
            cpdf = export_printable_process_cards_pdf(
                result,
                cards_dir / "全部零件_供打印工艺过程卡合集.pdf",
                selected_drawing_nos=[p.drawing_no for p in parts],
                include_costs=include_costs,
            )
            combined_pdf = str(cpdf)
        if include_printable_html and cards_dir is not None:
            chtml = export_printable_process_cards_html(
                result,
                cards_dir / "全部零件_供打印工艺过程卡合集.html",
                selected_drawing_nos=[p.drawing_no for p in parts],
                include_costs=include_costs,
            )
            combined_html = str(chtml)

        master_xlsx: Optional[str] = None
        if include_master_xlsx:
            filtered_res = (
                _build_subset_result(result, parts)
                if (selected_drawing_nos is not None and len(parts) != len(result.parts))
                else result
            )
            mp = export_master_workbook(filtered_res, base_dir / "工艺与成本汇总总表.xlsx")
            master_xlsx = str(mp)

        file_count = len(excel_files) + len(pdf_files) + int(bool(combined_pdf)) + int(bool(combined_html)) + int(bool(master_xlsx))
        return {
            "target_path": str(target),
            "as_zip": as_zip,
            "part_count": len(parts),
            "excel_files": excel_files,
            "pdf_files": pdf_files,
            "combined_pdf": combined_pdf,
            "combined_html": combined_html,
            "master_xlsx": master_xlsx,
            "file_count": file_count,
        }

    if not as_zip:
        target.mkdir(parents=True, exist_ok=True)
        return _populate_dir(target)

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mfg_batch_export_") as td:
        stage_root = Path(td)
        summary = _populate_dir(stage_root)
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item_p in sorted(stage_root.rglob("*")):
                if item_p.is_file():
                    arc_name = item_p.relative_to(stage_root).as_posix()
                    zf.write(item_p, arcname=arc_name)
        summary["excel_files"] = [
            Path(p).relative_to(stage_root).as_posix() for p in summary["excel_files"]
        ]
        summary["pdf_files"] = [
            Path(p).relative_to(stage_root).as_posix() for p in summary["pdf_files"]
        ]
        if summary["combined_pdf"]:
            summary["combined_pdf"] = Path(summary["combined_pdf"]).relative_to(stage_root).as_posix()
        if summary["combined_html"]:
            summary["combined_html"] = Path(summary["combined_html"]).relative_to(stage_root).as_posix()
        if summary["master_xlsx"]:
            summary["master_xlsx"] = Path(summary["master_xlsx"]).relative_to(stage_root).as_posix()
    return summary
