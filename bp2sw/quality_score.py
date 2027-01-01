"""Headless quality score computation and structured QA issue parser.

Strictly free of PySide6 / GUI dependencies so CLI, SaaS workers, and GUI
share one single source of truth for quality scores and defect parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import re
from typing import List, Literal, Optional

from .schemas import (
    QAIssue,
    TaskRecord,
    is_task_non_part,
    task_is_sw_complete,
)

_PARAMETRIC_CATEGORIES = frozenset(
    {
        "plate_with_holes",
        "shaft_or_bolt",
        "v_pulley",
        "bushing_or_flange",
        "profile_tube",
    }
)

_BULLET_ISSUE_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)、])\s*\[(?P<sev>CRITICAL|WARNING|INFO|严重|警告|提示)\]\s*(?P<body>.+?)\s*$",
    re.IGNORECASE,
)
_BARE_ISSUE_RE = re.compile(
    r"^\s*\[(?P<sev>CRITICAL|WARNING|INFO|严重|警告|提示)\]\s*(?P<body>.+?)\s*$",
    re.IGNORECASE,
)
_SUGGESTION_SPLIT_RE = re.compile(r"\s*(?:->|→|；|;)\s*(?:建议修复|修复建议|建议)\s*[:：]\s*")
_SEV_MAP = {
    "critical": "critical",
    "严重": "critical",
    "warning": "warning",
    "警告": "warning",
    "info": "info",
    "提示": "info",
}


@dataclass
class QualityScoreResult:
    score: Optional[int]
    grade: str
    source: Literal["qa_visual", "physics_auto", "none"]
    score_3d: Optional[int]
    score_2d: Optional[int]
    orig_dim_count: Optional[int]
    gen_dim_count: Optional[int]
    short_label: str
    sort_key: int
    tooltip: str
    tier: Literal["ok", "info", "warn", "err", "none"]


def _clamp_score(val: int, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, int(val)))


def _score_to_grade(score: Optional[int]) -> str:
    if score is None:
        return "-"
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 50:
        return "C"
    if score >= 30:
        return "D"
    return "F"


def _score_to_tier(score: Optional[int]) -> Literal["ok", "info", "warn", "err", "none"]:
    if score is None:
        return "none"
    if score >= 85:
        return "ok"
    if score >= 70:
        return "info"
    if score >= 50:
        return "warn"
    return "err"


def _weight_check_line(task: TaskRecord) -> str:
    if task.mass_diff_pct is None or not math.isfinite(task.mass_diff_pct):
        return ""
    bp = f"{task.bom_weight_kg:g} kg" if task.bom_weight_kg is not None else "-"
    calc = f"{task.calculated_mass_kg:.3f} kg" if task.calculated_mass_kg is not None else "-"
    return f"重量核对：蓝图 {bp} vs 3D计算 {calc}（偏差 {task.mass_diff_pct:+.1f}%）"


def compute_task_quality_score(task: TaskRecord) -> QualityScoreResult:
    """Compute unified quality score, grade, badge tier, sort key, and rich tooltip for `task`."""
    if is_task_non_part(task):
        return QualityScoreResult(
            score=None,
            grade="-",
            source="none",
            score_3d=None,
            score_2d=None,
            orig_dim_count=None,
            gen_dim_count=None,
            short_label="-",
            sort_key=-1,
            tooltip="非单一加工零件图（已跳过 3D 建模与质量评分）",
            tier="none",
        )

    # Priority 1: Visual QA score available (preserve historical score even if qa_status == "未质检")
    if (
        task.qa_score is not None
        or task.qa_3d_score is not None
        or task.qa_2d_score is not None
    ):
        score_3d = _clamp_score(task.qa_3d_score) if task.qa_3d_score is not None else None
        score_2d = _clamp_score(task.qa_2d_score) if task.qa_2d_score is not None else None
        if task.qa_score is not None:
            score = _clamp_score(task.qa_score)
        elif score_3d is not None and score_2d is not None:
            score = _clamp_score(round(0.6 * score_3d + 0.4 * score_2d))
        elif score_3d is not None:
            score = score_3d
        else:
            assert score_2d is not None
            score = score_2d

        grade = _score_to_grade(score)
        tier = _score_to_tier(score)
        if score_3d is not None and score_2d is not None:
            short_label = f"{grade} {score} (3D:{score_3d}/2D:{score_2d})"
        else:
            short_label = f"{grade} {score}"

        orig_dims = task.qa_orig_dim_count if (task.qa_orig_dim_count is not None and task.qa_orig_dim_count >= 0) else None
        gen_dims = task.qa_gen_dim_count if (task.qa_gen_dim_count is not None and task.qa_gen_dim_count >= 0) else None

        tip_lines: List[str] = [
            f"综合质量分：{score}/100（等级 {grade} | 来源：AI 视觉质检）",
        ]
        if (task.qa_status or "").strip() == "未质检":
            tip_lines.append("状态说明：当前质检状态为「未质检」，已保留历史视觉质检评分")
        if score_3d is not None or score_2d is not None:
            s3 = f"{score_3d}/100" if score_3d is not None else "-"
            s2 = f"{score_2d}/100" if score_2d is not None else "-"
            tip_lines.append(f"分项评分：3D 几何 {s3} | 2D 工程图 {s2}")
        if orig_dims is not None or gen_dims is not None:
            g_str = str(gen_dims) if gen_dims is not None else "-"
            o_str = str(orig_dims) if orig_dims is not None else "-"
            if gen_dims is not None and orig_dims is not None and orig_dims > 0:
                pct = min(999, round(gen_dims / orig_dims * 100))
                tip_lines.append(f"标注覆盖：{g_str} / {o_str} 项（覆盖率 {pct}%）")
            else:
                tip_lines.append(f"标注覆盖：{g_str} / {o_str} 项")
        wt_line = _weight_check_line(task)
        if wt_line:
            tip_lines.append(wt_line)
        summary_first = next(
            (ln.strip() for ln in (task.qa_summary or "").splitlines() if ln.strip()),
            "",
        )
        if summary_first:
            tip_lines.append(f"摘要：{summary_first[:120]}")

        return QualityScoreResult(
            score=score,
            grade=grade,
            source="qa_visual",
            score_3d=score_3d,
            score_2d=score_2d,
            orig_dim_count=orig_dims,
            gen_dim_count=gen_dims,
            short_label=short_label,
            sort_key=score,
            tooltip="\n".join(tip_lines),
            tier=tier,
        )

    # Priority 2: Objective physics / model auto-score when SolidWorks modeling is complete
    if task_is_sw_complete(task):
        spec = task.get_spec()
        basis: List[str] = []
        if spec is not None and spec.category in _PARAMETRIC_CATEGORIES:
            raw_score = 88.0
            basis.append(f"参数化模板 ({spec.category}) 基准 88")
        elif spec is not None and spec.category == "custom_script":
            raw_score = 76.0
            basis.append("异形件自定义脚本 (custom_script) 基准 76")
        else:
            raw_score = 76.0
            basis.append("已完成建模（缺少规格明细）基准 76")

        if spec is not None:
            conf = float(spec.confidence)
            if conf >= 0.92:
                raw_score += 4.0
                basis.append(f"高识图置信度 ({conf * 100:.0f}%) +4")
            elif conf < 0.85:
                conf_pen = min(15, max(1, round((0.85 - conf) / 0.85 * 15.0)))
                raw_score -= float(conf_pen)
                basis.append(f"识图置信度偏低 ({conf * 100:.0f}%) -{conf_pen}")

            if spec.warnings:
                warn_pen = min(12, 3 * len(spec.warnings))
                raw_score -= float(warn_pen)
                basis.append(f"识图警告 {len(spec.warnings)} 条 -{warn_pen}")

        failed_bosses = max(0, int(getattr(task, "failed_boss_count", 0) or 0))
        failed_cuts = max(0, int(task.failed_cut_count or 0))
        unconsumed_sketches = max(0, int(task.unconsumed_sketch_count or 0))

        mass_within_8pct = False
        if task.mass_diff_pct is not None and math.isfinite(task.mass_diff_pct):
            abs_diff = abs(float(task.mass_diff_pct))
            if abs_diff <= 5.0:
                raw_score += 8.0
                mass_within_8pct = True
                basis.append(f"重量偏差 {task.mass_diff_pct:+.1f}% (<=5%) +8")
            elif abs_diff <= 8.0:
                raw_score += 4.0
                mass_within_8pct = True
                basis.append(f"重量偏差 {task.mass_diff_pct:+.1f}% (5%~8%) +4")
            elif abs_diff <= 15.0:
                basis.append(f"重量偏差 {task.mass_diff_pct:+.1f}% (8%~15%) +0")
            elif abs_diff <= 25.0:
                raw_score -= 12.0
                basis.append(f"重量偏差 {task.mass_diff_pct:+.1f}% (15%~25%) -12")
            elif abs_diff <= 50.0:
                raw_score -= 28.0
                basis.append(f"重量偏差 {task.mass_diff_pct:+.1f}% (25%~50%) -28")
            else:
                raw_score -= 42.0
                basis.append(f"重量偏差异常 {task.mass_diff_pct:+.1f}% (>50%) -42")

        if failed_bosses > 0:
            fb_pen = min(45, 15 * failed_bosses)
            raw_score -= float(fb_pen)
            basis.append(f"凸台拉伸失败 {failed_bosses} 处 -{fb_pen}")
        if failed_cuts > 0:
            fc_pen = min(30, 10 * failed_cuts)
            raw_score -= float(fc_pen)
            basis.append(f"切除特征失败 {failed_cuts} 处 -{fc_pen}")
        elif failed_bosses == 0 and mass_within_8pct:
            raw_score += 3.0
            basis.append("0 失败切除/凸台且重量偏差<=8% +3")

        if unconsumed_sketches > 0:
            us_pen = min(20, 6 * unconsumed_sketches)
            raw_score -= float(us_pen)
            basis.append(f"未消耗草图 {unconsumed_sketches} 个 -{us_pen}")

        has_3d = any(bool(p) and os.path.exists(p) for p in (task.part_path, task.step_path))
        has_2d = any(bool(p) and os.path.exists(p) for p in (task.drawing_path, task.pdf_path, task.dwg_path))
        if not has_3d:
            raw_score -= 5.0
            basis.append("缺少 3D 模型输出文件 -5")
        if not has_2d:
            raw_score -= 5.0
            basis.append("缺少 2D 工程图/PDF 输出文件 -5")

        score = _clamp_score(round(raw_score), lo=15, hi=96)
        grade = _score_to_grade(score)
        tier = _score_to_tier(score)
        tip_lines = [
            f"质量初评：{score}/100（等级 {grade} | 来源：客观物理与产物初评，未执行 AI 视觉质检）",
        ]
        wt_line = _weight_check_line(task)
        if wt_line:
            tip_lines.append(wt_line)
        tip_lines.append("评分依据：" + "；".join(basis))
        tip_lines.append("提示：运行 AI 视觉质检后将更新为 3D/2D 分项实测评分。")

        return QualityScoreResult(
            score=score,
            grade=grade,
            source="physics_auto",
            score_3d=None,
            score_2d=None,
            orig_dim_count=None,
            gen_dim_count=None,
            short_label=f"初评 {score}",
            sort_key=score,
            tooltip="\n".join(tip_lines),
            tier=tier,
        )

    # Priority 3: SW modeling failed
    if "失败" in (task.sw_status or ""):
        return QualityScoreResult(
            score=0,
            grade="F",
            source="none",
            score_3d=None,
            score_2d=None,
            orig_dim_count=None,
            gen_dim_count=None,
            short_label="建模失败",
            sort_key=0,
            tooltip="SolidWorks 建模失败（0 分 / F），请查看执行日志或检查规格/脚本错误。",
            tier="err",
        )

    # Priority 4: Not yet modeled or inspected
    return QualityScoreResult(
        score=None,
        grade="-",
        source="none",
        score_3d=None,
        score_2d=None,
        orig_dim_count=None,
        gen_dim_count=None,
        short_label="-",
        sort_key=-1,
        tooltip="尚未完成 SolidWorks 建模或视觉质检",
        tier="none",
    )


def _parse_legacy_issue_lines(text: str) -> List[QAIssue]:
    issues: List[QAIssue] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _BULLET_ISSUE_RE.match(line) or _BARE_ISSUE_RE.match(line)
        if not m:
            continue
        sev_key = m.group("sev").strip().lower()
        severity = _SEV_MAP.get(sev_key)
        if severity is None:
            continue
        body = m.group("body").strip()
        if not body:
            continue
        parts = _SUGGESTION_SPLIT_RE.split(body, maxsplit=1)
        desc = parts[0].strip()
        fix = parts[1].strip() if len(parts) > 1 else ""
        if not desc:
            continue
        issues.append(
            QAIssue(
                severity=severity,  # type: ignore[arg-type]
                description=desc,
                suggested_fix=fix,
                category="",
            )
        )
    return issues


def parse_task_qa_issues(task: TaskRecord) -> List[QAIssue]:
    """Parse structured QAIssue items from `task.qa_issues_json`, falling back to legacy summary bullets."""
    raw_json = (task.qa_issues_json or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            out: List[QAIssue] = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                try:
                    out.append(QAIssue.model_validate(item))
                except Exception:
                    continue
            return out

    from_summary = _parse_legacy_issue_lines(task.qa_summary)
    if from_summary:
        return from_summary
    return _parse_legacy_issue_lines(task.qa_last_issues)
