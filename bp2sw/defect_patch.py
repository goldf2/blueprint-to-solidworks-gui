"""Defect region cropping, surgical incremental SW script patching, and regression backup helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import ast
import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

from .image_utils import load_oriented_pil_image
from .schemas import (
    BlueprintSpec,
    DrawingDimensionItem,
    QAIssue,
    ScriptPatchResponse,
    TaskRecord,
    coerce_non_neg_int,
    coerce_rework_fail_history,
    is_task_non_part,
)
from .sw_engine import _validate_custom_script_ast

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:python|py)?\s*\r?\n(.*?)\r?\n```\s*$",
    re.DOTALL | re.IGNORECASE,
)
_SAFE_TID_RE = re.compile(r"[^A-Za-z0-9._-]+")

_ARTIFACT_FIELDS: Tuple[str, ...] = (
    "part_path",
    "drawing_path",
    "pdf_path",
    "dwg_path",
    "step_path",
    "preview_3d_path",
    "preview_3d_back_path",
    "preview_drw_path",
)


class ScriptPatchApplyError(ValueError):
    """Raised when an incremental script patch cannot be safely applied or fails AST validation."""


@dataclass
class DefectCropInfo:
    index: int
    label: str
    bbox_orig: List[int]
    crop_path: str
    width: int
    height: int


@dataclass
class TaskPatchBackup:
    task_id: str
    backup_dir: str
    custom_script: str
    spec_json: str
    qa_score: Optional[int]
    qa_3d_score: Optional[int]
    qa_2d_score: Optional[int]
    qa_status: str
    qa_summary: str
    qa_issues_json: str
    qa_last_issues: str
    calculated_mass_kg: Optional[float]
    mass_diff_pct: Optional[float]
    sw_status: str
    artifact_paths: Dict[str, str] = field(default_factory=dict)
    backed_up_files: Dict[str, str] = field(default_factory=dict)


def _strip_code_fences(code: str) -> str:
    text = (code or "").strip()
    if not text:
        return ""
    m = _CODE_FENCE_RE.match(text)
    if m:
        return m.group(1).strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return text


def _load_badge_font(size: int) -> ImageFont.ImageFont:
    for font_path in (
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.isfile(font_path):
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def crop_defect_regions(
    image_path: str,
    rotation_deg: int,
    issues: Sequence[QAIssue],
    out_dir: str,
    *,
    pad_ratio: float = 0.18,
    max_crops: int = 4,
    target_max_side: int = 1200,
) -> Tuple[str, List[DefectCropInfo]]:
    """Render an annotated full overview PNG and padded, upscaled defect region crops."""
    if not image_path or not os.path.isfile(image_path):
        raise FileNotFoundError(f"原蓝图文件不存在: {image_path}")

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    full_img = load_oriented_pil_image(image_path, rotation_deg, max_side=4096)
    try:
        rgb_full = full_img.convert("RGB")
        w, h = rgb_full.size
        min_pad = max(32, int(0.04 * min(w, h)))
        limit_crops = max(0, int(max_crops))

        # Collect valid issues with bbox_orig (1-based display indices match overview labels)
        crops: List[DefectCropInfo] = []
        marked_entries: List[Tuple[int, List[int], str]] = []
        for idx, iss in enumerate(issues, start=1):
            if iss.bbox_orig is None or len(iss.bbox_orig) != 4:
                continue
            y1n, x1n, y2n, x2n = iss.bbox_orig
            marked_entries.append((idx, [y1n, x1n, y2n, x2n], (iss.description or "").strip()))
            if len(crops) >= limit_crops:
                continue

            px1 = int(round(x1n / 1000.0 * w))
            py1 = int(round(y1n / 1000.0 * h))
            px2 = int(round(x2n / 1000.0 * w))
            py2 = int(round(y2n / 1000.0 * h))
            bw = max(1, px2 - px1)
            bh = max(1, py2 - py1)
            pad_x = max(min_pad, int(round(bw * pad_ratio)))
            pad_y = max(min_pad, int(round(bh * pad_ratio)))
            cx1 = max(0, px1 - pad_x)
            cy1 = max(0, py1 - pad_y)
            cx2 = min(w, px2 + pad_x)
            cy2 = min(h, py2 + pad_y)
            if cx2 <= cx1 or cy2 <= cy1:
                continue

            crop = rgb_full.crop((cx1, cy1, cx2, cy2))
            cw, ch = crop.size
            max_side_crop = max(cw, ch)
            if max_side_crop < 420:
                scale = min(2.0, float(target_max_side) / float(max(1, max_side_crop)))
                if scale > 1.01:
                    crop = crop.resize(
                        (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                        Image.Resampling.LANCZOS,
                    )
            elif max_side_crop > target_max_side:
                scale = float(target_max_side) / float(max_side_crop)
                crop = crop.resize(
                    (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                    Image.Resampling.LANCZOS,
                )

            crop_file = str(out_path / f"defect_crop_{idx}.png")
            crop.save(crop_file, format="PNG")
            short_desc = (iss.description or "").strip()[:36] or "缺陷局部放大图"
            crops.append(
                DefectCropInfo(
                    index=idx,
                    label=f"#{idx} {short_desc}",
                    bbox_orig=[y1n, x1n, y2n, x2n],
                    crop_path=crop_file,
                    width=crop.width,
                    height=crop.height,
                )
            )
            crop.close()

        # Render annotated overview (max_side=1600)
        ov_max_side = 1600
        if max(w, h) > ov_max_side:
            ov_scale = float(ov_max_side) / float(max(w, h))
            overview = rgb_full.resize(
                (max(1, int(round(w * ov_scale))), max(1, int(round(h * ov_scale)))),
                Image.Resampling.LANCZOS,
            )
        else:
            overview = rgb_full.copy()

        if marked_entries:
            draw = ImageDraw.Draw(overview)
            ow, oh = overview.size
            stroke_w = max(2, int(round(min(ow, oh) / 300.0)))
            font_sz = max(14, int(round(min(ow, oh) / 42.0)))
            font = _load_badge_font(font_sz)
            for idx, (y1n, x1n, y2n, x2n), _desc in marked_entries:
                ox1 = int(round(x1n / 1000.0 * ow))
                oy1 = int(round(y1n / 1000.0 * oh))
                ox2 = int(round(x2n / 1000.0 * ow))
                oy2 = int(round(y2n / 1000.0 * oh))
                draw.rectangle([ox1, oy1, ox2, oy2], outline=(220, 38, 38), width=stroke_w)
                badge_txt = str(idx)
                tb = draw.textbbox((0, 0), badge_txt, font=font)
                tw = max(10, tb[2] - tb[0])
                th = max(10, tb[3] - tb[1])
                pad_b = 4
                bx1 = max(0, ox1)
                by1 = max(0, oy1 - th - pad_b * 2)
                bx2 = min(ow, bx1 + tw + pad_b * 2)
                by2 = min(oh, by1 + th + pad_b * 2)
                draw.rectangle([bx1, by1, bx2, by2], fill=(220, 38, 38))
                draw.text((bx1 + pad_b, by1 + pad_b - tb[1]), badge_txt, fill=(255, 255, 255), font=font)

        overview_path = str(out_path / "annotated_overview.png")
        overview.save(overview_path, format="PNG")
        overview.close()
        if rgb_full is not full_img:
            rgb_full.close()
        return overview_path, crops
    finally:
        try:
            full_img.close()
        except Exception:
            pass


def build_script_patch_prompt(
    *,
    spec: BlueprintSpec,
    base_script: str,
    defect_instructions: str,
    has_overview: bool,
    crop_labels: Sequence[str],
    source_dxf_path: str = "",
    vector_summary: str = "",
    previous_patch_error: str = "",
) -> str:
    """Build shared prompt instructing all AI agents to emit a minimal ScriptPatchResponse."""
    img_lines: List[str] = []
    if has_overview:
        img_lines.append("- 图1：扶正后的完整原始蓝图（红框数字编号对应下方缺陷清单）。")
    for idx, lbl in enumerate(crop_labels, start=1):
        img_lines.append(f"- 局部放大图{idx}：{lbl}")
    img_block = "\n".join(img_lines) if img_lines else "- （本次未提供额外图像）"

    dxf_block = (
        f"\n- 可用 source_dxf_path: `{source_dxf_path}`（如需引入真实 DXF 样条轮廓可调用 import_dxf_sketch，切勿运行终端查看 DXF）"
        if source_dxf_path
        else ""
    )
    vec_block = f"\nCAD 矢量摘要：{vector_summary.strip()}" if (vector_summary or "").strip() else ""
    err_block = (
        f"\n【上次补丁应用或执行失败，请修正】\n{previous_patch_error.strip()}"
        if (previous_patch_error or "").strip()
        else ""
    )

    return (
        "你是中文 SolidWorks 2016–2026 Python COM 局部增量修补专家。\n"
        "跨版本兼容要求：避免使用仅 SW 2020+/2021+ 可用的 API（如 CreateMassProperty2、SaveAs3、SetDisplayMode4、FeatureCut4、HoleWizard6），优先使用已提供的辅助函数或 SW 2016+ 通用 API（如 FeatureExtrusion2、FeatureCut3、FeatureRevolve2、InsertRefPlane）。\n"
        "现有 `base_script` 已经成功构建了零件主体，请**冻结并保留所有已验证正常工作的特征**，严禁无故重写或删除已有主体代码。\n"
        "请严格输出符合 `ScriptPatchResponse` JSON Schema 的最小外科式补丁：\n"
        "1. **优先使用 `mode='append'`**：仅在 `append_code` 中编写缺失特征（如漏画的孔、槽、倒角、凸台、筋板）追加到脚本末尾；"
        "使用三大标准基准面或偏置基准面（`fm.InsertRefPlane(8 / 264, dist_m, 0, 0, 0, 0)`），严禁调用 `SelectByRay`。\n"
        "2. **局部改尺寸/参数使用 `mode='edit'`**：在 `edits` 列表中给出 `{search, replace}`，其中 `search` 必须在 `base_script` 中**精确且唯一匹配**（可同时附带 `append_code` 补充新特征）。\n"
        "3. **仅在原脚本结构确实无法局部修补时**才使用 `mode='full'` 并在 `full_python_code` 中给出完整代码。\n"
        "4. **漏标 2D 尺寸**：请把缺失的尺寸/孔标/倒角/公差条目写入 `add_drawing_annotations`（若仅漏标且 3D 无需改动，可留空 `append_code` 和 `edits`）。\n"
        "5. **单位与沙箱规范**：草图单位一律为【米】（`mm / 1000.0`）；0 参 COM 方法禁止加括号，重建统一使用 `unwrap(doc.EditRebuild3)`；"
        "禁止 `import` 除 `math` 外的任何模块，禁止引用 `win32com`/`pythoncom`/`os`/`subprocess`/`eval`/`exec`/`open`/`getattr` 或 `__dunder__`。\n\n"
        f"参考图片说明：\n{img_block}\n\n"
        f"待修补缺陷清单：\n{(defect_instructions or '').strip() or '请对照红框区域补充缺失特征并修正错误尺寸。'}\n"
        f"{dxf_block}{vec_block}{err_block}\n\n"
        f"零件规格摘要 JSON：\n{spec.model_dump_json(indent=2)}\n\n"
        f"现有 base_script：\n{base_script}"
    )


def is_2d_annotation_only_issues(issues: Sequence[QAIssue]) -> bool:
    """Return True when issues are non-empty and exclusively 2D annotation / title-block / layout defects."""
    if not issues:
        return False
    for iss in issues:
        if iss.category == "geometry_3d" or iss.defect_type == "missing_feature":
            return False
        if iss.category not in ("drawing_2d", "title_block") and iss.defect_type not in (
            "missing_annotation",
            "layout_overlap",
        ):
            return False
    return True


def can_use_incremental_patch(
    task: TaskRecord,
    issues: Sequence[QAIssue],
    *,
    force_incremental: bool = False,
) -> Tuple[bool, str]:
    """Determine whether a task is eligible for surgical incremental patching."""
    spec = task.get_spec()
    if spec is None:
        return False, "缺少结构化规格 JSON"
    if is_task_non_part(task):
        return False, "非零件图不支持补修"
    has_script = bool((task.custom_script or "").strip())
    has_2d_only_part = (
        is_2d_annotation_only_issues(issues)
        and bool(task.part_path)
        and os.path.isfile(task.part_path)
    )
    if not has_script and not has_2d_only_part:
        return False, "缺少现有 SolidWorks 脚本且非纯 2D 漏标"
    if (
        not force_incremental
        and task.qa_3d_score is not None
        and int(task.qa_3d_score) < 55
    ):
        return False, "3D 评分低于 55，建议全量重建"
    return True, "ok"


def _normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _apply_single_edit(script: str, op_search: str, op_replace: str) -> str:
    """Apply one exact unique search/replace operation with line-ending/whitespace-normalized fallback."""
    if not op_search:
        raise ScriptPatchApplyError("edit 补丁的 search 字段为空，无法安全匹配。")
    norm_script = _normalize_lines(script)
    norm_search = _normalize_lines(op_search)
    norm_replace = _normalize_lines(op_replace)

    exact_count = norm_script.count(norm_search)
    if exact_count == 1:
        return norm_script.replace(norm_search, norm_replace, 1)
    if exact_count > 1:
        raise ScriptPatchApplyError(
            f"edit 补丁匹配到 {exact_count} 处重复片段，存在歧义，拒绝应用。"
        )

    # Fallback: line-by-line right-stripped / trimmed matching
    script_lines = norm_script.split("\n")
    search_lines = [ln.strip() for ln in norm_search.strip("\n").split("\n")]
    if not search_lines or all(not ln for ln in search_lines):
        raise ScriptPatchApplyError("edit 补丁的 search 内容无效。")
    win_len = len(search_lines)
    matches: List[int] = []
    for i in range(0, len(script_lines) - win_len + 1):
        if all(script_lines[i + j].strip() == search_lines[j] for j in range(win_len)):
            matches.append(i)
    if len(matches) == 1:
        idx = matches[0]
        new_lines = script_lines[:idx] + norm_replace.strip("\n").split("\n") + script_lines[idx + win_len :]
        return "\n".join(new_lines)
    if len(matches) > 1:
        raise ScriptPatchApplyError(
            f"edit 补丁（忽略缩进/空白后）匹配到 {len(matches)} 处重复片段，存在歧义，拒绝应用。"
        )
    snippet = norm_search.strip().splitlines()[0][:60] if norm_search.strip() else ""
    raise ScriptPatchApplyError(f"edit 补丁未在原脚本中找到匹配片段: {snippet}")


def apply_script_patch(base_script: str, patch: ScriptPatchResponse) -> Tuple[str, str]:
    """Apply a ScriptPatchResponse to base_script and validate the merged AST against the SW sandbox."""
    norm_base = _normalize_lines(base_script or "").strip()
    mode = patch.mode or "append"
    has_ann_only = bool(patch.add_drawing_annotations)
    append_clean = _strip_code_fences(patch.append_code)

    if mode == "full":
        full_clean = _strip_code_fences(patch.full_python_code)
        if not full_clean:
            if has_ann_only and norm_base:
                merged = norm_base
                summary = "annotation_only"
            else:
                raise ScriptPatchApplyError("mode='full' 补丁缺少 full_python_code。")
        else:
            merged = full_clean
            summary = "full"
    elif mode == "edit":
        if not patch.edits and not append_clean:
            if has_ann_only and norm_base:
                merged = norm_base
                summary = "annotation_only"
            else:
                raise ScriptPatchApplyError("mode='edit' 补丁未提供任何 edits 或 append_code。")
        else:
            working = norm_base
            for op in patch.edits:
                working = _apply_single_edit(working, op.search, op.replace)
            if append_clean:
                working = (
                    f"{working}\n\n# === 局部增量补丁 ===\n{append_clean}"
                    if working
                    else append_clean
                )
            merged = working
            if patch.edits and append_clean:
                summary = f"edit({len(patch.edits)})+append"
            elif patch.edits:
                summary = f"edit({len(patch.edits)})"
            else:
                summary = "append"
    else:
        if not append_clean:
            if has_ann_only and norm_base:
                merged = norm_base
                summary = "annotation_only"
            else:
                raise ScriptPatchApplyError("mode='append' 补丁为空（no-op），且无新增 2D 标注。")
        else:
            merged = (
                f"{norm_base}\n\n# === 局部增量补丁 ===\n{append_clean}"
                if norm_base
                else append_clean
            )
            summary = "append"

    if not merged.strip():
        raise ScriptPatchApplyError("补丁应用后脚本为空。")

    if merged.strip() == norm_base and not has_ann_only:
        raise ScriptPatchApplyError("补丁未对脚本产生任何实际修改（no-op），且无新增 2D 标注。")

    try:
        tree = ast.parse(merged)
    except SyntaxError as exc:
        raise ScriptPatchApplyError(f"补丁合并后存在 Python 语法错误: {exc}") from exc

    has_rebuild_attr = any(
        isinstance(node, ast.Attribute) and node.attr == "EditRebuild3"
        for node in ast.walk(tree)
    )
    if merged.strip() != norm_base and not has_rebuild_attr:
        merged = f"{merged}\nunwrap(doc.EditRebuild3)"

    try:
        _validate_custom_script_ast(merged)
    except SyntaxError as exc:
        raise ScriptPatchApplyError(f"补丁合并后存在 Python 语法错误: {exc}") from exc
    except ValueError as exc:
        raise ScriptPatchApplyError(f"补丁未通过安全沙箱检查: {exc}") from exc

    return merged, summary


def merge_incremental_drawing_annotations(
    existing: Sequence[DrawingDimensionItem],
    added: Sequence[DrawingDimensionItem],
) -> List[DrawingDimensionItem]:
    """Merge new 2D drawing annotation items into existing list, deduplicating while preserving order."""
    out: List[DrawingDimensionItem] = []
    seen: set[Tuple[str, Optional[float], str]] = set()

    def _key(item: DrawingDimensionItem) -> Tuple[str, Optional[float], str]:
        val = round(float(item.value_mm), 3) if item.value_mm is not None else None
        return (
            (item.label or "").strip().lower(),
            val,
            (item.notes or "").strip().lower(),
        )

    for item in existing:
        if not isinstance(item, DrawingDimensionItem):
            continue
        k = _key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    for item in added:
        if not isinstance(item, DrawingDimensionItem):
            continue
        k = _key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def _safe_tid_folder(task_id: str) -> str:
    cleaned = _SAFE_TID_RE.sub("_", (task_id or "task").strip()).strip("._")
    return cleaned[:64] or "task"


def create_task_patch_backup(task: TaskRecord, backup_root: str) -> TaskPatchBackup:
    """Save a rolling single-slot backup of task state and existing exported artifact files."""
    slot_dir = Path(backup_root) / "_patch_backups" / _safe_tid_folder(task.task_id)
    if slot_dir.exists():
        shutil.rmtree(slot_dir, ignore_errors=True)
    slot_dir.mkdir(parents=True, exist_ok=True)

    artifact_paths: Dict[str, str] = {}
    backed_up_files: Dict[str, str] = {}
    for attr in _ARTIFACT_FIELDS:
        orig_path = str(getattr(task, attr, "") or "")
        artifact_paths[attr] = orig_path
        if orig_path and os.path.isfile(orig_path):
            ext = Path(orig_path).suffix
            dst = slot_dir / f"{attr}{ext}"
            try:
                shutil.copy2(orig_path, dst)
                backed_up_files[attr] = str(dst)
            except OSError as exc:
                logger.warning("Failed backing up %s (%s): %s", attr, orig_path, exc)

    return TaskPatchBackup(
        task_id=task.task_id,
        backup_dir=str(slot_dir),
        custom_script=task.custom_script or "",
        spec_json=task.spec_json or "",
        qa_score=task.qa_score,
        qa_3d_score=task.qa_3d_score,
        qa_2d_score=task.qa_2d_score,
        qa_status=task.qa_status or "未质检",
        qa_summary=task.qa_summary or "",
        qa_issues_json=task.qa_issues_json or "",
        qa_last_issues=task.qa_last_issues or "",
        calculated_mass_kg=task.calculated_mass_kg,
        mass_diff_pct=task.mass_diff_pct,
        sw_status=task.sw_status or "待建模",
        artifact_paths=artifact_paths,
        backed_up_files=backed_up_files,
    )


def restore_task_patch_backup(task: TaskRecord, backup: TaskPatchBackup) -> Tuple[bool, List[str]]:
    """Atomically restore exported artifacts from backup; update task metadata only if all files succeed."""
    failed_files: List[str] = []
    for attr, saved_file in backup.backed_up_files.items():
        orig_path = backup.artifact_paths.get(attr, "")
        if not orig_path:
            continue
        if not saved_file or not os.path.isfile(saved_file):
            logger.warning("Patch backup file missing for %s: %s", attr, saved_file)
            failed_files.append(f"{attr}: {orig_path} (备份文件缺失)")
            continue
        tmp_path: Optional[str] = None
        try:
            parent_dir = Path(orig_path).parent
            parent_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".bp2sw_restore_", suffix=Path(orig_path).suffix, dir=str(parent_dir))
            try:
                with os.fdopen(fd, "wb") as dst_f, open(saved_file, "rb") as src_f:
                    shutil.copyfileobj(src_f, dst_f)
                    dst_f.flush()
                    os.fsync(dst_f.fileno())
            except Exception:
                raise
            os.replace(tmp_path, orig_path)
            tmp_path = None
        except OSError as exc:
            logger.warning("Failed atomically restoring %s -> %s: %s", saved_file, orig_path, exc)
            failed_files.append(f"{attr}: {orig_path} ({exc})")
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    if failed_files:
        return False, failed_files

    for attr in _ARTIFACT_FIELDS:
        if attr in backup.artifact_paths:
            setattr(task, attr, backup.artifact_paths[attr])

    task.custom_script = backup.custom_script
    task.spec_json = backup.spec_json
    task.qa_score = backup.qa_score
    task.qa_3d_score = backup.qa_3d_score
    task.qa_2d_score = backup.qa_2d_score
    task.qa_status = backup.qa_status
    task.qa_summary = backup.qa_summary
    task.qa_issues_json = backup.qa_issues_json
    task.qa_last_issues = backup.qa_last_issues
    task.calculated_mass_kg = backup.calculated_mass_kg
    task.mass_diff_pct = backup.mass_diff_pct
    task.sw_status = backup.sw_status
    task.rework_pending = False
    task.rework_awaiting_qa = False
    task.rework_last_kind = ""
    return True, []


def cleanup_task_patch_backup(backup: Optional[TaskPatchBackup]) -> None:
    """Remove the rolling backup directory for a single task backup safely."""
    if backup is None or not backup.backup_dir:
        return
    try:
        shutil.rmtree(backup.backup_dir, ignore_errors=True)
    except OSError as exc:
        logger.debug("cleanup_task_patch_backup ignored error: %s", exc)


_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|;,]+")
_POSIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:/])/(?:Users|home|tmp|var|opt|root|mnt|Volumes|private|etc)/[^\s\"'<>|;,]+"
)


def _basename_only(raw_path: str) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    return os.path.basename(raw.replace("\\", "/"))


def _redact_local_paths(text: str) -> str:
    """Replace embedded Windows/POSIX absolute local paths with '<path>/<basename>'."""
    if not text:
        return ""

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0).rstrip(").:]")
        suffix = match.group(0)[len(raw):]
        base = _basename_only(raw)
        return (f"<path>/{base}" if base else "<path>") + suffix

    redacted = _WIN_ABS_PATH_RE.sub(_repl, str(text))
    redacted = _POSIX_ABS_PATH_RE.sub(_repl, redacted)
    return redacted


def _sorted_count_dict(counts: Dict[str, int]) -> Dict[str, int]:
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _atomic_write_utf8(path: str, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".bp2sw_report_", suffix=target.suffix, dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, str(target))
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_rework_lessons_summary(tasks: Sequence[TaskRecord]) -> Dict[str, Any]:
    """Build an anonymized, descending-ranked summary of stubborn post-rework failures."""
    stubborn = [t for t in tasks if coerce_non_neg_int(t.rework_fail_count) > 0]
    stubborn.sort(
        key=lambda t: (
            -coerce_non_neg_int(t.rework_fail_count),
            int(t.qa_3d_score) if t.qa_3d_score is not None else 10**9,
            int(t.qa_score) if t.qa_score is not None else 10**9,
        )
    )

    by_defect_type: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    by_rework_kind: Dict[str, int] = {}
    by_model: Dict[str, int] = {}
    total_rework_failures = 0
    high_freq_task_count = 0
    entries: List[Dict[str, Any]] = []

    for t in stubborn:
        cnt = coerce_non_neg_int(t.rework_fail_count)
        total_rework_failures += cnt
        if cnt >= 2:
            high_freq_task_count += 1

        spec = t.get_spec()
        cat = spec.category if spec is not None else "unknown"
        by_category[cat] = by_category.get(cat, 0) + cnt

        history = coerce_rework_fail_history(t.rework_fail_history)
        sanitized_history: List[Dict[str, Any]] = []
        if history:
            for h in history:
                h_kind = str(h.get("kind") or "full_rework").strip() or "full_rework"
                by_rework_kind[h_kind] = by_rework_kind.get(h_kind, 0) + 1
                h_model = str(h.get("model") or t.ai_model_used or "unknown").strip() or "unknown"
                by_model[h_model] = by_model.get(h_model, 0) + 1
                raw_dts = h.get("defect_types")
                if isinstance(raw_dts, list):
                    for dt in raw_dts:
                        dt_s = str(dt or "").strip()
                        if dt_s:
                            by_defect_type[dt_s] = by_defect_type.get(dt_s, 0) + 1
                h_copy = dict(h)
                if isinstance(h_copy.get("summary"), str):
                    h_copy["summary"] = _redact_local_paths(h_copy["summary"])
                sanitized_history.append(h_copy)
        else:
            m_name = str(t.ai_model_used or "unknown").strip() or "unknown"
            by_model[m_name] = by_model.get(m_name, 0) + cnt

        entries.append(
            {
                "drawing_number": t.drawing_number,
                "part_name": t.part_name,
                "source_file": _basename_only(t.source_path or t.image_path),
                "category": cat,
                "rework_fail_count": cnt,
                "qa_status": t.qa_status,
                "qa_score": t.qa_score,
                "qa_3d_score": t.qa_3d_score,
                "qa_2d_score": t.qa_2d_score,
                "ai_model_used": t.ai_model_used,
                "history": sanitized_history,
            }
        )

    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "total_tasks": len(tasks),
        "stubborn_task_count": len(stubborn),
        "high_freq_task_count": high_freq_task_count,
        "total_rework_failures": total_rework_failures,
        "by_defect_type": _sorted_count_dict(by_defect_type),
        "by_category": _sorted_count_dict(by_category),
        "by_rework_kind": _sorted_count_dict(by_rework_kind),
        "by_model": _sorted_count_dict(by_model),
        "tasks": entries,
    }


def _format_rework_lessons_markdown(report: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# Rework Failure Lessons Report",
        "",
        f"- Generated at: {report.get('generated_at', '')}",
        f"- Total tasks: {report.get('total_tasks', 0)}",
        f"- Stubborn tasks (>= 1 fail): {report.get('stubborn_task_count', 0)}",
        f"- High-frequency tasks (>= 2 fails): {report.get('high_freq_task_count', 0)}",
        f"- Total accumulated rework failures: {report.get('total_rework_failures', 0)}",
        "",
    ]

    for title, key in (
        ("By Defect Type", "by_defect_type"),
        ("By Category", "by_category"),
        ("By Rework Kind", "by_rework_kind"),
        ("By Model", "by_model"),
    ):
        bucket = report.get(key) or {}
        if bucket:
            lines.append(f"## {title}")
            for k, v in bucket.items():
                lines.append(f"- `{k}`: {v}")
            lines.append("")

    entries = report.get("tasks") or []
    lines.append("## Ranked Stubborn Tasks")
    if not entries:
        lines.append("No tasks with post-rework failures recorded.")
    else:
        lines.append("| Rank | Drawing | Part | Source File | Category | Fail Count | 3D | Overall | Status |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for idx, item in enumerate(entries, start=1):
            s3 = "-" if item.get("qa_3d_score") is None else str(item["qa_3d_score"])
            so = "-" if item.get("qa_score") is None else str(item["qa_score"])
            lines.append(
                f"| {idx} | {item.get('drawing_number', '')} | {item.get('part_name', '')} "
                f"| {item.get('source_file', '')} | {item.get('category', '')} "
                f"| {item.get('rework_fail_count', 0)} | {s3} | {so} | {item.get('qa_status', '')} |"
            )
    lines.append("")
    return "\n".join(lines)


def export_rework_lessons_report(
    tasks: Sequence[TaskRecord],
    json_path: str,
    md_path: str = "",
) -> Dict[str, Any]:
    """Export anonymized post-rework failure lessons report as atomic JSON (and optional Markdown)."""
    report = build_rework_lessons_summary(tasks)
    _atomic_write_utf8(json_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    if (md_path or "").strip():
        _atomic_write_utf8(md_path, _format_rework_lessons_markdown(report))
    return report


REWORK_LESSONS_HEADER: str = "【历史返工失败教训（切勿重复以下错误）】"


def _is_3d_or_manual_issue(issue: QAIssue) -> bool:
    return (
        issue.category == "geometry_3d"
        or issue.defect_type == "missing_feature"
        or issue.source == "manual"
    )


def filter_issues_for_rework(
    issues: Sequence[QAIssue],
    *,
    acceptance_mode: str = "3d_and_2d",
) -> List[QAIssue]:
    """Filter QA issues for rework according to acceptance_mode without ever emptying a non-empty list."""
    items = list(issues)
    if acceptance_mode != "3d_only" or not items:
        return items
    focused = [iss for iss in items if _is_3d_or_manual_issue(iss)]
    return focused if focused else items


def should_prefer_full_rework_over_patch(task: TaskRecord) -> Tuple[bool, str]:
    """Return (True, reason) when a task is better served by full rework than incremental patching."""
    raw_3d = task.qa_3d_score
    if raw_3d is not None and not isinstance(raw_3d, bool):
        try:
            score_3d = int(raw_3d)
        except (TypeError, ValueError):
            score_3d = None
        if score_3d is not None and score_3d < 55:
            return (True, f"3D 评分过低 ({score_3d} < 55)，建议全局返工重建主体")

    history = coerce_rework_fail_history(task.rework_fail_history)
    patch_fails = sum(
        1 for entry in history if entry.get("kind") in ("patch_3d", "patch_rollback")
    )
    if patch_fails >= 2:
        return (
            True,
            f"局部补修已累计失败 {patch_fails} 次，原脚本结构可能不适合继续打补丁，建议全局返工",
        )
    return (False, "")


def format_recent_rework_lessons(task: TaskRecord, *, max_items: int = 2) -> str:
    """Format the most recent rework failure lessons with local paths scrubbed."""
    if isinstance(max_items, bool):
        return ""
    try:
        limit = int(max_items)
    except (TypeError, ValueError):
        return ""
    if limit <= 0:
        return ""

    history = coerce_rework_fail_history(task.rework_fail_history)
    if not history:
        return ""

    start_idx = max(0, len(history) - limit)
    lines: List[str] = []
    for round_idx, entry in enumerate(history[start_idx:], start=start_idx + 1):
        raw_summary = entry.get("summary")
        if not isinstance(raw_summary, str):
            continue
        cleaned = re.sub(r"\s+", " ", _redact_local_paths(raw_summary)).strip()
        if not cleaned:
            continue
        if len(cleaned) > 160:
            cleaned = cleaned[:157] + "..."
        kind = str(entry.get("kind") or "full_rework").strip() or "full_rework"
        lines.append(f"- 第{round_idx}次 ({kind}): {cleaned}")

    if not lines:
        return ""
    return f"{REWORK_LESSONS_HEADER}\n" + "\n".join(lines)
