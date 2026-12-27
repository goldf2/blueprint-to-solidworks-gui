"""BOM Excel importer and color-coded progress tracker exporter."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .schemas import TaskRecord


def normalize_drawing_no(raw: str) -> str:
    """Normalize drawing numbers so '42202/01', '42202-01', '42202-1' match cleanly."""
    s = str(raw or "").strip().upper()
    s = s.replace("\\", "/").replace("_", "-").replace(" ", "")
    # Convert /01 -> -1, -01 -> -1
    m = re.match(r"^([A-Z0-9]+)[/-]0*(\d+)$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return s


def guess_drawing_no_from_filename(filepath: str) -> str:
    stem = Path(filepath).stem
    # Remove suffixes like -gigapixel-scale-4_00x or _upright
    stem = re.sub(r"[-_](gigapixel.*|upright|rotated)$", "", stem, flags=re.IGNORECASE)
    return stem.strip()


def load_bom_excel(xlsx_path: str) -> Dict[str, Dict[str, str]]:
    """
    Parse a BOM Excel workbook (such as BOM.xlsx or 零件清单.xlsx).
    Returns dict keyed by normalized drawing_number -> {drawing_number, part_name, material, qty, weight_kg}.
    """
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb.active
    bom: Dict[str, Dict[str, str]] = {}

    header_row = None
    col_map: Dict[str, int] = {}

    for r in range(1, min(15, ws.max_row + 1)):
        row_vals = [str(ws.cell(r, c).value or "").replace(" ", "") for c in range(1, min(15, ws.max_column + 1))]
        if any("图号" in v for v in row_vals) or any("名称" in v for v in row_vals):
            header_row = r
            for idx, v in enumerate(row_vals, start=1):
                if "图号" in v and "drawing_number" not in col_map:
                    col_map["drawing_number"] = idx
                elif "名称" in v and "part_name" not in col_map:
                    col_map["part_name"] = idx
                elif "材料" in v and "material" not in col_map:
                    col_map["material"] = idx
                elif ("件数" in v or "数量" in v) and "qty" not in col_map:
                    col_map["qty"] = idx
                elif ("净重" in v or "重量" in v) and "weight" not in col_map:
                    col_map["weight"] = idx
            break

    # Fallback heuristic for headerless BOMs (B=图号, C=名称, D=材料, E=件数, F=净重)
    if header_row is None:
        header_row = 1
        col_map = {"drawing_number": 2, "part_name": 3, "material": 4, "qty": 5, "weight": 6}

    for r in range(header_row + 1, ws.max_row + 1):
        dno_raw = ws.cell(r, col_map.get("drawing_number", 1)).value
        if dno_raw is None:
            continue
        dno_str = str(dno_raw).strip()
        if not dno_str or not re.search(r"\d", dno_str):
            continue
        norm = normalize_drawing_no(dno_str)
        name_val = str(ws.cell(r, col_map.get("part_name", 2)).value or "").strip() if "part_name" in col_map else ""
        mat_val = str(ws.cell(r, col_map.get("material", 4)).value or "").strip() if "material" in col_map else ""
        qty_val = str(ws.cell(r, col_map.get("qty", 5)).value or "").strip() if "qty" in col_map else ""
        wt_raw = ws.cell(r, col_map.get("weight", 6)).value if "weight" in col_map else None
        wt_float: Optional[float] = None
        if wt_raw is not None:
            try:
                wt_float = float(str(wt_raw).strip())
            except Exception:
                wt_float = None

        bom[norm] = {
            "drawing_number": dno_str,
            "part_name": name_val,
            "material": mat_val,
            "qty": qty_val,
            "weight_kg": wt_float,
        }

    wb.close()
    return bom


def export_progress_excel(tasks: List[TaskRecord], xlsx_path: str) -> str:
    """Export all task statuses, mass checks, file paths, and QA scores to a clean Excel workbook."""
    Path(xlsx_path).parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "建模与出图进度表"

    headers = [
        "序号", "图号", "名称", "材料", "BOM件数",
        "识图状态", "SolidWorks状态", "视觉QA状态", "QA评分",
        "蓝图重量(kg)", "3D计算重量(kg)", "重量偏差(%)",
        "原蓝图路径", "3D零件路径(.SLDPRT)", "工程图路径(.SLDDRW)", "PDF路径(.pdf)", "备注 / QA摘要",
    ]

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=9.5)
    thin = Side(border_style="thin", color="D0D7DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    fill_ok = PatternFill("solid", fgColor="DCFCE7")
    fill_warn = PatternFill("solid", fgColor="FEF9C3")
    fill_err = PatternFill("solid", fgColor="FEE2E2")
    fill_run = PatternFill("solid", fgColor="DBEAFE")

    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(1, col_idx, h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 26

    def status_fill(val: str):
        if any(k in val for k in ("完成", "通过", "已核对")):
            return fill_ok
        if any(k in val for k in ("失败", "错误", "未通过")):
            return fill_err
        if any(k in val for k in ("中", "运行", "排队")):
            return fill_run
        if any(k in val for k in ("警告", "存疑", "待复核")):
            return fill_warn
        return None

    for i, t in enumerate(tasks, start=1):
        r = i + 1
        row_data = [
            i,
            t.drawing_number,
            t.part_name,
            t.material,
            t.bom_qty,
            t.analyze_status,
            t.sw_status,
            t.qa_status,
            t.qa_score if t.qa_score is not None else "",
            t.bom_weight_kg if t.bom_weight_kg is not None else "",
            round(t.calculated_mass_kg, 3) if t.calculated_mass_kg is not None else "",
            f"{t.mass_diff_pct:+.1f}%" if t.mass_diff_pct is not None else "",
            t.image_path,
            t.part_path,
            t.drawing_path,
            t.pdf_path,
            " | ".join(filter(None, [t.qa_summary, t.notes])),
        ]
        for c_idx, val in enumerate(row_data, start=1):
            cell = ws.cell(r, c_idx, val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if c_idx <= 12 else "left",
                vertical="center",
                wrap_text=(c_idx == 17),
            )
            if c_idx in (6, 7, 8):
                fl = status_fill(str(val))
                if fl:
                    cell.fill = fl
            elif c_idx == 12 and t.mass_diff_pct is not None and abs(t.mass_diff_pct) > 25:
                cell.fill = fill_warn

    widths = [6, 14, 14, 14, 9, 12, 14, 12, 9, 13, 14, 12, 34, 34, 34, 34, 42]
    for idx, w in enumerate(widths, start=1):
        col_letter = openpyxl.utils.get_column_letter(idx)
        ws.column_dimensions[col_letter].width = w

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:Q{max(len(tasks) + 1, 2)}"

    # Summary sheet
    ws2 = wb.create_sheet("统计汇总")
    total = len(tasks)
    analyzed = sum(1 for t in tasks if "完成" in t.analyze_status or "已核对" in t.analyze_status)
    sw_done = sum(1 for t in tasks if "完成" in t.sw_status)
    qa_pass = sum(1 for t in tasks if "通过" in t.qa_status)
    summary_rows = [
        ("总图纸数", total),
        ("已完成 Gemini 识图", analyzed),
        ("已完成 SolidWorks 建模与出图", sw_done),
        ("视觉 QA 通过", qa_pass),
        ("总体完成率", f"{(sw_done / total * 100.0):.1f}%" if total else "0.0%"),
    ]
    for r_idx, (k, v) in enumerate(summary_rows, start=1):
        ws2.cell(r_idx, 1, k).font = Font(name="Microsoft YaHei", size=10, bold=True)
        ws2.cell(r_idx, 2, v).font = Font(name="Microsoft YaHei", size=10)
    ws2.column_dimensions["A"].width = 28
    ws2.column_dimensions["B"].width = 16

    wb.save(xlsx_path)
    wb.close()
    return xlsx_path
