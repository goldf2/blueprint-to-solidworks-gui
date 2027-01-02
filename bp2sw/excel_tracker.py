"""BOM Excel importer and color-coded progress tracker exporter."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .schemas import TaskRecord, is_non_part_spec, is_qa_failed, is_qa_passed

if TYPE_CHECKING:
    from .config import AppConfig


def normalize_drawing_no(raw: str) -> str:
    """Normalize drawing numbers so '42202/01', '42202-01', '42202-1' match cleanly."""
    s = str(raw or "").strip().upper()
    s = s.replace("\\", "/").replace("_", "-").replace(" ", "")
    # Convert /01 -> -1, -01 -> -1
    m = re.match(r"^([A-Z0-9]+)[/-]0*(\d+)$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return s


_TEMP_DRAWING_NO_RE = re.compile(r"^(?:cli|render)_[0-9a-f]{4,}(?:\.[a-z0-9]+)?$", re.IGNORECASE)
_PLACEHOLDER_DRAWING_NO_PREFIXES: Tuple[str, ...] = ("未注", "未标", "未知")
_PLACEHOLDER_DRAWING_NO_EXACT = frozenset(
    {
        "",
        "空白",
        "无图号",
        "无件号",
        "待定",
        "待补",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "untitled",
        "temp",
        "tmp",
        "-",
        "--",
        "/",
    }
)


def guess_drawing_no_from_filename(filepath: str) -> str:
    stem = Path(filepath).stem
    # Remove suffixes like -gigapixel-scale-4_00x or _upright
    stem = re.sub(r"[-_](gigapixel.*|upright|rotated)$", "", stem, flags=re.IGNORECASE)
    return stem.strip()


def is_placeholder_drawing_no(raw: str) -> bool:
    """Return True if raw drawing number is blank, a temp filename, or a placeholder token."""
    s = str(raw or "").strip()
    if not s:
        return True
    if s.lower() in _PLACEHOLDER_DRAWING_NO_EXACT:
        return True
    if _TEMP_DRAWING_NO_RE.match(s):
        return True
    if s.startswith(_PLACEHOLDER_DRAWING_NO_PREFIXES):
        return True
    return False


def resolve_best_drawing_no(
    candidate: str,
    existing: str = "",
    source_path: str = "",
    image_path: str = "",
) -> str:
    """Pick the best non-placeholder drawing number across candidate, existing, and file paths."""
    cand = str(candidate or "").strip()
    if not is_placeholder_drawing_no(cand):
        return cand
    exist = str(existing or "").strip()
    if not is_placeholder_drawing_no(exist):
        return exist
    for p in (source_path, image_path):
        if p:
            guessed = guess_drawing_no_from_filename(p)
            if not is_placeholder_drawing_no(guessed):
                return guessed
    return exist or cand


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
        "识图状态", "SolidWorks状态", "视觉质检状态", "质检评分",
        "蓝图重量(kg)", "3D计算重量(kg)", "重量偏差(%)",
        "原蓝图路径", "3D零件路径(.SLDPRT)", "工程图路径(.SLDDRW)", "PDF路径(.pdf)", "备注 / 质检摘要",
        "总Token", "Token明细(入/出/思)", "AI耗时(s)", "AI模型", "返工仍未通过次数",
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
    fill_skip = PatternFill("solid", fgColor="E2E8F0")

    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(1, col_idx, h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 26

    def status_fill(val: str):
        if any(k in val for k in ("失败", "错误", "未通过")):
            return fill_err
        if "跳过" in val:
            return fill_skip
        if any(k in val for k in ("待返工", "返工", "待复检")):
            return fill_warn
        if any(k in val for k in ("完成", "通过", "已核对")):
            return fill_ok
        if any(k in val for k in ("中", "运行", "排队")):
            return fill_run
        if any(k in val for k in ("警告", "存疑", "待复核")):
            return fill_warn
        return None

    for i, t in enumerate(tasks, start=1):
        r = i + 1
        has_ai = t.ai_total_tokens > 0 or t.ai_call_count > 0
        resolved_tok = (
            t.ai_total_tokens
            if t.ai_total_tokens > 0
            else (t.ai_input_tokens + t.ai_output_tokens + t.ai_thinking_tokens)
        )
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
            resolved_tok if has_ai else "",
            f"{t.ai_input_tokens}/{t.ai_output_tokens}/{t.ai_thinking_tokens}" if has_ai else "",
            round(t.ai_elapsed_sec, 1) if has_ai else "",
            t.ai_model_used if has_ai else "",
            int(t.rework_fail_count) if (t.rework_fail_count or 0) > 0 else "",
        ]
        for c_idx, val in enumerate(row_data, start=1):
            cell = ws.cell(r, c_idx, val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if c_idx <= 12 or c_idx in (18, 19, 20, 22) else "left",
                vertical="center",
                wrap_text=(c_idx == 17),
            )
            if c_idx in (6, 7, 8):
                fl = status_fill(str(val))
                if fl:
                    cell.fill = fl
            elif c_idx == 12 and t.mass_diff_pct is not None and abs(t.mass_diff_pct) > 25:
                cell.fill = fill_warn
            elif c_idx == 22 and (t.rework_fail_count or 0) >= 2:
                cell.fill = fill_err if int(t.rework_fail_count) >= 3 else fill_warn

    widths = [6, 14, 14, 14, 9, 12, 14, 12, 9, 13, 14, 12, 34, 34, 34, 34, 42, 12, 20, 11, 22, 16]
    for idx, w in enumerate(widths, start=1):
        col_letter = openpyxl.utils.get_column_letter(idx)
        ws.column_dimensions[col_letter].width = w

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}{max(len(tasks) + 1, 2)}"

    # Summary sheet
    ws2 = wb.create_sheet("统计汇总")
    total = len(tasks)
    analyzed = sum(1 for t in tasks if "完成" in t.analyze_status or "已核对" in t.analyze_status)
    sw_done = sum(1 for t in tasks if "完成" in t.sw_status)
    sw_skip = sum(1 for t in tasks if "跳过" in t.sw_status)
    qa_pass = sum(1 for t in tasks if is_qa_passed(t.qa_status))
    qa_fail = sum(1 for t in tasks if is_qa_failed(t.qa_status))
    stubborn_cnt = sum(1 for t in tasks if (t.rework_fail_count or 0) > 0)
    total_fails = sum(max(0, int(t.rework_fail_count or 0)) for t in tasks)
    counted = [t for t in tasks if t.ai_total_tokens > 0 or t.ai_call_count > 0]
    total_tok = sum(
        t.ai_total_tokens if t.ai_total_tokens > 0 else (t.ai_input_tokens + t.ai_output_tokens + t.ai_thinking_tokens)
        for t in counted
    )
    total_in = sum(t.ai_input_tokens for t in counted)
    total_out = sum(t.ai_output_tokens for t in counted)
    total_think = sum(t.ai_thinking_tokens for t in counted)
    total_cache = sum(t.ai_cache_read_tokens for t in counted)
    avg_tok = round(total_tok / len(counted), 1) if counted else 0
    avg_sec = round(sum(t.ai_elapsed_sec for t in counted) / len(counted), 1) if counted else 0.0
    buildable = max(total - sw_skip, 0)

    summary_rows = [
        ("总图纸数", total),
        ("已完成 Gemini 识图", analyzed),
        ("已完成 SolidWorks 建模与出图", sw_done),
        ("视觉质检通过", qa_pass),
    ]
    if qa_fail > 0:
        summary_rows.append(("视觉质检未通过", qa_fail))
    if total_fails > 0:
        summary_rows.append(("累计返工仍未通过", f"{stubborn_cnt} 张 / 累计 {total_fails} 次"))
    if sw_skip > 0:
        summary_rows.append(("已跳过非零件图", sw_skip))
    summary_rows.extend([
        ("总体完成率", f"{(sw_done / buildable * 100.0):.1f}%" if buildable else "0.0%"),
        ("已统计 AI Token 任务数", len(counted)),
        ("累计总 Token", total_tok),
        ("累计输入 Token", total_in),
        ("累计输出 Token", total_out),
        ("累计思考 Token", total_think),
        ("累计缓存命中 Token", total_cache),
        ("单张平均 Token", avg_tok),
        ("单张平均 AI 耗时 (s)", avg_sec),
    ])
    for r_idx, (k, v) in enumerate(summary_rows, start=1):
        ws2.cell(r_idx, 1, k).font = Font(name="Microsoft YaHei", size=10, bold=True)
        ws2.cell(r_idx, 2, v).font = Font(name="Microsoft YaHei", size=10)

    if counted:
        model_stats: Dict[str, List[TaskRecord]] = {}
        for t in counted:
            key = t.ai_model_used or "未知模型"
            model_stats.setdefault(key, []).append(t)

        hdr_row = len(summary_rows) + 2
        model_headers = ["AI 模型", "任务数", "总调用次数", "累计 Token", "单张平均 Token", "单张平均耗时(s)"]
        for c_idx, mh in enumerate(model_headers, start=1):
            cell = ws2.cell(hdr_row, c_idx, mh)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border
        for m_offset, model_name in enumerate(sorted(model_stats.keys()), start=1):
            m_tasks = model_stats[model_name]
            m_cnt = len(m_tasks)
            m_calls = sum(x.ai_call_count for x in m_tasks)
            m_tok = sum(
                x.ai_total_tokens if x.ai_total_tokens > 0 else (x.ai_input_tokens + x.ai_output_tokens + x.ai_thinking_tokens)
                for x in m_tasks
            )
            m_avg_tok = round(m_tok / m_cnt, 1) if m_cnt else 0
            m_avg_sec = round(sum(x.ai_elapsed_sec for x in m_tasks) / m_cnt, 1) if m_cnt else 0.0
            m_row = hdr_row + m_offset
            for c_idx, val in enumerate([model_name, m_cnt, m_calls, m_tok, m_avg_tok, m_avg_sec], start=1):
                cell = ws2.cell(m_row, c_idx, val)
                cell.font = body_font
                cell.border = border
                cell.alignment = Alignment(horizontal="left" if c_idx == 1 else "center", vertical="center")

    for col_letter, width in (("A", 28), ("B", 16), ("C", 14), ("D", 14), ("E", 16), ("F", 16)):
        ws2.column_dimensions[col_letter].width = width

    tmp_path = f"{xlsx_path}.{os.getpid()}.{threading.get_ident()}.tmp.xlsx"
    try:
        try:
            wb.save(tmp_path)
        finally:
            wb.close()
        os.replace(tmp_path, xlsx_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return xlsx_path


_TRANSIENT_FAILURE_MARKERS: Tuple[str, ...] = (
    "失败",
    "错误",
    "-2147",
    "超时",
    "已断开",
    "保存文件失败",
    "套筒/法兰旋转建模失败",
)


def _sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", (name or "Part").strip())


_QUARANTINE_DIR_NAMES_LOWER = frozenset(
    {
        "99_重复隔离区_quarantine",
        "_重复隔离区_quarantine",
        "99_回收站_trash",
        "_回收站_trash",
    }
)


def _valid_output_file(p: Path) -> bool:
    try:
        if any(part.lower() in _QUARANTINE_DIR_NAMES_LOWER for part in p.parts):
            return False
        if not p.is_file() or p.stat().st_size <= 0:
            return False
        lock_file = p.parent / f"~${p.name}"
        if lock_file.exists():
            return False
        return True
    except (OSError, ValueError):
        return False


def reconcile_tasks_with_disk_outputs(
    tasks: List[TaskRecord],
    cfg: AppConfig,
    exclude_task_ids: Optional[Set[str]] = None,
) -> int:
    """Recover completed task states strictly from non-empty unlocked output files on disk."""
    need_keep_prt = bool(cfg.export_sldprt or cfg.export_slddrw)
    need_step = bool(cfg.export_step)
    need_slddrw = bool(cfg.export_slddrw)
    need_pdf = bool(cfg.export_pdf)
    need_dwg = bool(cfg.export_dwg)
    if not (need_keep_prt or need_step or need_slddrw or need_pdf or need_dwg):
        return 0

    parts_root = cfg.resolve_parts_dir()
    drws_root = cfg.resolve_drawings_dir()
    prev_dir = Path(cfg.output_dir) / "_previews"
    recovered = 0

    for task in tasks:
        sw_status = task.sw_status or ""
        if "完成" in sw_status or "跳过" in sw_status:
            continue
        if is_non_part_spec(task.get_spec()):
            continue
        if exclude_task_ids and task.task_id in exclude_task_ids:
            continue
        if any(tok in sw_status for tok in ("排队中", "建模中")):
            continue

        spec_dno = ""
        spec_pname = ""
        raw_spec = (task.spec_json or "").strip()
        if raw_spec:
            try:
                spec_data = json.loads(raw_spec)
                if isinstance(spec_data, dict):
                    spec_dno = str(spec_data.get("drawing_number") or "").strip()
                    spec_pname = str(spec_data.get("part_name") or "").strip()
            except (TypeError, ValueError):
                pass

        dno = spec_dno or (task.drawing_number or "").strip()
        pname = spec_pname or (task.part_name or "").strip()
        if not dno and not pname:
            continue

        base_name = _sanitize_filename(f"{dno}_{pname}")
        parts_dir, drws_dir = parts_root, drws_root
        grp = (task.source_group or "").strip()
        if grp:
            sub = _sanitize_filename(grp.replace("/", "_").replace("\\", "_")).strip(". ")[:48]
            if sub and sub not in (".", ".."):
                cand_p = (parts_root / sub).resolve()
                cand_d = (drws_root / sub).resolve()
                if cand_p.is_relative_to(parts_root.resolve()) and cand_d.is_relative_to(drws_root.resolve()):
                    parts_dir = parts_root / sub
                    drws_dir = drws_root / sub

        actual_part_path = parts_dir / f"{base_name}.SLDPRT"
        step_path = parts_dir / f"{base_name}.STEP"
        drw_path = drws_dir / f"{base_name}.SLDDRW"
        pdf_path = drws_dir / f"{base_name}.pdf"
        dwg_path = drws_dir / f"{base_name}.dwg"

        required_paths: List[Path] = []
        if need_keep_prt:
            required_paths.append(actual_part_path)
        if need_step:
            required_paths.append(step_path)
        if need_slddrw:
            required_paths.append(drw_path)
        if need_pdf:
            required_paths.append(pdf_path)
        if need_dwg:
            required_paths.append(dwg_path)

        if not all(_valid_output_file(p) for p in required_paths):
            continue

        task.sw_status = "完成"
        if need_keep_prt:
            task.part_path = str(actual_part_path)
        if need_step:
            task.step_path = str(step_path)
        if need_slddrw:
            task.drawing_path = str(drw_path)
        if need_pdf:
            task.pdf_path = str(pdf_path)
        if need_dwg:
            task.dwg_path = str(dwg_path)

        prev_tag = _sanitize_filename(task.task_id)[:16]
        for attr, suffix in (("preview_3d_path", "_3d.png"), ("preview_drw_path", "_drw.png")):
            for cand in (
                prev_dir / f"{base_name}_{prev_tag}{suffix}",
                prev_dir / f"{base_name}{suffix}",
            ):
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        setattr(task, attr, str(cand))
                        break
                except (OSError, ValueError):
                    continue

        cur_notes = (task.notes or "").strip()
        if not cur_notes or any(marker in cur_notes for marker in _TRANSIENT_FAILURE_MARKERS):
            task.notes = "已从输出目录自动恢复已完成建模产物"
        recovered += 1

    return recovered
