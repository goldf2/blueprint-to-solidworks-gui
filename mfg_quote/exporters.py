"""Exporters for 8-sheet Master Excel workbook, GB/T process cards (MD & HTML), and customer quotations."""

from __future__ import annotations

import base64
import datetime as _dt
import html
import io
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageOps, UnidentifiedImageError

from mfg_quote.models import PartItem, ProcessStep, ProjectAnalysisResult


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
    cleaned = _INVALID_FILENAME_RE.sub("_", text.strip())
    return cleaned.strip("._") or "part"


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

    # =========================================================================
    # Sheet 3: 逐件工艺与成本明细 (29 columns: A..AC)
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

    for idx, p in enumerate(result.parts, start=2):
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

    parts_last_data = len(result.parts) + 1
    parts_tot_row = parts_last_data + 1
    ws_parts.cell(parts_tot_row, 2, "合计")
    ws_parts.cell(parts_tot_row, 3, f"共 {len(result.parts)} 种零件")
    if result.parts:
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
    for p in result.parts:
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
            "★ 瓶颈工种" if w.is_bottleneck else "正常",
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
    ws_overview["B2"] = _safe_excel_text(result.rates.preset_name)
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
            f"共 {result.total_part_types} 种 / {result.total_piece_count} 件（已核验规格 {result.specs_verified_count} 种）",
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

    module_totals: Dict[str, Tuple[int, int, float]] = {}
    for p in result.parts:
        cnt, pcs, amt = module_totals.get(p.module, (0, 0, 0.0))
        module_totals[p.module] = (cnt + 1, pcs + p.qty * batch_sets, round(amt + p.batch_cost, 2))

    mod_rows_html = []
    for idx, (mod_name, (cnt, pcs, amt)) in enumerate(sorted(module_totals.items()), start=1):
        mod_rows_html.append(
            f"<tr><td class='center'>{idx}</td><td>{_esc(mod_name)}</td>"
            f"<td class='center'>{cnt} 种 / {pcs} 件</td><td class='num'>¥{amt:,.2f}</td></tr>"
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
      费率标准：{_esc(result.rates.preset_name)} &nbsp;|&nbsp; 预计交期：{result.total_working_days:.1f} 工作日（约 {result.total_calendar_days} 日历天）
    </div>
  </div>
  <div class="kpi-grid">
    <div class="kpi"><div class="lbl">{final_quote_title}</div><div class="val">¥{result.grand_total_quote:,.2f}</div></div>
    <div class="kpi"><div class="lbl">单台折合报价</div><div class="val">¥{result.unit_machine_quote:,.2f}</div></div>
    <div class="kpi"><div class="lbl">预计生产交期</div><div class="val">{result.total_calendar_days} 日历天</div></div>
    <div class="kpi"><div class="lbl">自制/外购种数</div><div class="val">{result.total_part_types} / {len(result.purchased_items)} 项</div></div>
  </div>

  <h2>一、报价汇总表</h2>
  <table>
    <thead><tr><th>序号</th><th>报价分项</th><th>说明</th><th class="num">金额 (RMB)</th></tr></thead>
    <tbody>
      <tr><td class="center">1</td><td>自制件核算总成本</td><td>含原材料/焊辅、机加工、铆焊、外协热处理、表面处理及工装费（{result.total_part_types}种）</td><td class="num">¥{result.self_made_cost:,.2f}</td></tr>
      <tr><td class="center">2</td><td>整机机械总装、试车与涂装</td><td>整机装配调试 {result.final_assembly_hours:.1f} 工时</td><td class="num">¥{result.final_assembly_cost:,.2f}</td></tr>
      <tr><td class="center">3</td><td>外购机电与标准件配套</td><td>电机、减速机、轴承、电控箱及GB紧固件（{len(result.purchased_items)}项）</td><td class="num">¥{result.purchased_cost:,.2f}</td></tr>
      <tr><td class="center">4</td><td>直接制造成本小计</td><td>分项 1 + 2 + 3</td><td class="num"><b>¥{result.direct_cost_subtotal:,.2f}</b></td></tr>
      <tr><td class="center">5</td><td>制造管理费与企业利润</td><td>管理费 {result.rates.overhead_pct:.1f}% (¥{result.overhead_cost:,.2f}) + 利润 {result.rates.profit_pct:.1f}% (¥{result.profit_cost:,.2f})</td><td class="num">¥{result.overhead_cost + result.profit_cost:,.2f}</td></tr>
      <tr><td class="center">6</td><td>未税报价合计</td><td>不含增值税总额</td><td class="num"><b>¥{result.subtotal_excl_vat:,.2f}</b></td></tr>
      <tr><td class="center">7</td><td>{_esc(vat_label)}</td><td>{'开具增值税专用发票' if result.rates.include_vat else '如需开票另计增值税'}</td><td class="num">¥{result.vat_cost:,.2f}</td></tr>
      <tr class="grand-row"><td class="center">★</td><td colspan="2">{final_quote_title}（{batch_sets} 台/套）</td><td class="num">¥{result.grand_total_quote:,.2f}</td></tr>
    </tbody>
  </table>

  <h2>二、自制件按模块制造费用明细</h2>
  <table>
    <thead><tr><th class="center">序号</th><th>功能模块</th><th class="center">规格/件数</th><th class="num">核算费用 (RMB)</th></tr></thead>
    <tbody>{''.join(mod_rows_html)}</tbody>
  </table>

  <h2>三、外购件与标准件清单</h2>
  <table>
    <thead><tr><th class="center">序号</th><th>名称</th><th>规格型号</th><th class="center">批次数量</th><th class="num">单价 (RMB)</th><th class="num">小计 (RMB)</th></tr></thead>
    <tbody>{''.join(pur_rows_html)}</tbody>
  </table>

  <h2>四、商务条款与交货说明</h2>
  <div class="terms">
    1. <b>交货周期</b>：自合同生效及预付款到账之日起 <b>{result.total_calendar_days} 个日历天</b>（车间有效生产 {result.total_working_days:.1f} 工作日，当前产能瓶颈工种为「{_esc(result.bottleneck_workcenter)}」）。<br />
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
    ws.merge_cells("A1:E1")
    ws["A1"] = f"{_safe_excel_text(result.project_name)} — 设备制造商务报价单"
    ws["A1"].font = _TITLE_FONT
    ws.row_dimensions[1].height = 28

    ws["A2"] = "报价日期"
    ws["B2"] = today_str
    ws["C2"] = "报价批量(台)"
    ws["D2"] = batch_sets
    ws["E2"] = f"预计交期：{result.total_calendar_days} 日历天"

    headers = ["序号", "报价分项", "明细说明", "数量/比例", "金额 (RMB)"]
    for c_idx, h_text in enumerate(headers, start=1):
        ws.cell(4, c_idx, h_text)
    _style_header_row(ws, 4, len(headers))

    q_rows = [
        (1, "自制件核算总成本", f"{result.total_part_types}种自制件（含材料、机加、铆焊、热处理、表面处理）", f"{result.total_piece_count} 件", result.self_made_cost),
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

    ws.freeze_panes = "A5"
    _auto_fit_columns(ws, max_w=50.0)
    wb.save(xlsx_path)

    return html_path, xlsx_path
