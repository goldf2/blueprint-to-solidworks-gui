"""Zero-API-call automatic model complexity router ("auto" mode).

Scores blueprint analysis (Stage 1) and SolidWorks custom script generation (Stage 2)
complexity deterministically from filename/BOM hints, vector summaries, image ink/edge
density, BlueprintSpec features, and rework feedback, then routes to the matching model
tier with rework escalation and model-aware timeout floors.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Sequence, Tuple

from .schemas import BlueprintSpec, coerce_non_neg_int

logger = logging.getLogger(__name__)

AUTO_MODEL_SENTINEL = "auto"
AUTO_MODEL_DISPLAY = "auto (自动挡 · 按图纸复杂度分级)"

ModelTier = Literal["fast", "balanced", "high"]
RoutingStage = Literal["analyze", "script"]

_AUTO_ALIASES = frozenset({"auto", "自动", "自动挡"})

_TIER_LABELS: Dict[str, str] = {
    "fast": "轻量",
    "balanced": "中等",
    "high": "高复杂",
}

_TIER_MODELS: Dict[str, Dict[str, str]] = {
    "antigravity_cli": {
        "fast": "gemini-helium-medium",
        "balanced": "gemini-4-neon-medium",
        "high": "gemini-4-neon-high",
    },
    "gemini_api": {
        "fast": "gemini-helium",
        "balanced": "gemini-4-carbon",
        "high": "gemini-4-neon",
    },
    "openai_api": {
        "fast": "gpt-4.1-mini",
        "balanced": "gpt-5.2",
        "high": "gpt-5.4",
    },
    "codex_cli": {
        "fast": "gpt-5.2",
        "balanced": "gpt-5.3-codex",
        "high": "gpt-5.4",
    },
}

_ANALYZE_CRITICAL_HEAVY_KEYWORDS: Tuple[str, ...] = (
    "本台",
    "床身",
    "木模",
    "钻孔图",
    "箱体",
)

_ANALYZE_HEAVY_KEYWORDS: Tuple[str, ...] = (
    "本台",
    "床身",
    "机身",
    "木模",
    "钻孔图",
    "箱体",
    "壳体",
    "铸件",
    "护盖",
    "护罩",
    "油槽",
    "蜗轮",
    "蜗杆",
    "斜齿轮",
    "螺旋伞齿轮",
    "凸轮",
    "摇臂",
    "焊接",
    "多腔",
    "加工图",
)

_ANALYZE_MEDIUM_KEYWORDS: Tuple[str, ...] = (
    "支架",
    "固定座",
    "滑板",
    "导轨",
    "法兰",
    "座",
    "阀体",
    "齿轮",
    "链轮",
    "带轮",
    "夹钳",
    "连杆",
    "拨叉",
    "曲轴",
)

_ANALYZE_SIMPLE_KEYWORDS: Tuple[str, ...] = (
    "垫片",
    "垫圈",
    "平垫",
    "挡圈",
    "圆柱销",
    "定位销",
    "平键",
    "螺母",
    "螺栓",
    "固定片",
    "压板",
    "衬套",
    "轴套",
    "隔套",
    "跑道",
    "顶杆",
)

_SCRIPT_HEAVY_KEYWORDS: Tuple[str, ...] = (
    "本台",
    "床身",
    "木模",
    "钻孔图",
    "铸件",
    "多腔",
    "空腔",
    "斜筋",
    "钣金",
    "折弯",
    "焊接",
    "护盖",
    "护罩",
    "补强板",
    "油槽",
    "斜齿轮",
    "蜗轮",
    "蜗杆",
    "凸轮",
    "阶梯轴承孔",
    "圆弧开口",
    "剖视",
    "详图",
)

_SCRIPT_SIMPLE_KEYWORDS: Tuple[str, ...] = (
    "平板",
    "垫片",
    "固定片",
    "直条",
    "跑道",
    "单折弯",
)

_SHEET_SIZE_RE = re.compile(r"(?<![A-Za-z0-9])(A0|A1|A2|A3\+|A3)(?![A-Za-z0-9])", re.IGNORECASE)
_ENTITY_COUNT_RE = re.compile(
    r"(?:实体|entities?|entity|图元)\s*[:=：]?\s*(\d+)|(\d+)\s*(?:个?(?:实体|图元)|entities?)",
    re.IGNORECASE,
)
_SPLINE_COUNT_RE = re.compile(r"spline\s*[:=：]?\s*(\d+)|(\d+)\s*spline", re.IGNORECASE)
_BLANK_HEAVY_RE = re.compile(
    r"(?:铸件|铸造|焊接|焊件|钣金|折弯|casting|cast|weld|sheet[\s_-]*metal)",
    re.IGNORECASE,
)


def is_auto_model(value: Optional[str]) -> bool:
    """Return True when a configured model string represents Auto Mode."""
    low = (value or "").strip().lower()
    if not low:
        return False
    return low in _AUTO_ALIASES or low.startswith("auto (") or low.startswith("auto(")


def normalize_model_setting(value: Optional[str]) -> str:
    """Normalize display labels like AUTO_MODEL_DISPLAY back to canonical 'auto'."""
    if is_auto_model(value):
        return AUTO_MODEL_SENTINEL
    return (value or "").strip()


@dataclass
class ModelRoutingDecision:
    tier: ModelTier
    score: int
    model: str
    engine: str
    stage: RoutingStage
    escalated: bool
    timeout_floor_s: int
    reasons: List[str] = field(default_factory=list)

    def summary_line(self) -> str:
        prefix = "[自动挡·返工升档]" if self.escalated else "[自动挡]"
        tier_label = _TIER_LABELS.get(self.tier, self.tier)
        detail = "/".join(self.reasons[:4]) if self.reasons else "常规图纸"
        return (
            f"{prefix} 复杂度 {self.score}/100 ({tier_label}: {detail}) "
            f"-> 选用模型 {self.model}"
        )


def recommended_timeout_s_for_model(model: str, base_timeout_ms: int = 240000) -> int:
    """Compute a safe minimum CLI timeout (seconds) for the selected model tier."""
    try:
        base_s = max(240, int(float(base_timeout_ms) / 1000.0))
    except (TypeError, ValueError, OverflowError):
        base_s = 240
    m = (model or "").strip().lower()
    if (
        "neon-high" in m
        or "carbon-high" in m
        or "hydrogen-high" in m
        or m.endswith("-high")
    ):
        return max(base_s, 480)
    if (
        "neon-medium" in m
        or "carbon-medium" in m
        or "hydrogen-medium" in m
        or m in ("gemini-4-neon", "gemini-4-carbon", "gpt-5.4", "gpt-5.3-codex")
    ):
        return max(base_s, 360)
    return base_s


def _clamp_score(score: int) -> int:
    return max(0, min(100, int(score)))


def _escalate_tier(tier: ModelTier) -> ModelTier:
    if tier == "fast":
        return "balanced"
    if tier == "balanced":
        return "high"
    return "high"


def _parse_float(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        cleaned = value.strip().lower().replace("kg", "").strip()
        if not cleaned:
            return None
        try:
            f = float(cleaned)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _matched_keywords(text: str, keywords: Sequence[str]) -> List[str]:
    hits: List[str] = []
    for kw in keywords:
        if kw in text and kw not in hits:
            hits.append(kw)
    return hits


_IMAGE_PROBE_CACHE_MAX = 2048
_IMAGE_PROBE_CACHE_LOCK = threading.Lock()
_IMAGE_PROBE_CACHE: Dict[Tuple[str, int, int], Tuple[int, str]] = {}


def _probe_image_complexity(image_path: str) -> Tuple[int, str]:
    """Optional fast ink/edge density probe using Pillow with bounded stat-keyed cache. Never raises."""
    if not image_path or not os.path.isfile(image_path):
        return 0, ""
    try:
        st = os.stat(image_path)
    except OSError:
        return 0, ""
    cache_key = (os.path.normcase(os.path.abspath(image_path)), int(st.st_size), int(st.st_mtime_ns))
    with _IMAGE_PROBE_CACHE_LOCK:
        cached = _IMAGE_PROBE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return 0, ""

    try:
        with Image.open(image_path) as img:
            gray = img.convert("L")
            gray.thumbnail((600, 600))
            w, h = gray.size
            if w < 8 or h < 8:
                result = (0, "")
                with _IMAGE_PROBE_CACHE_LOCK:
                    while len(_IMAGE_PROBE_CACHE) >= _IMAGE_PROBE_CACHE_MAX and cache_key not in _IMAGE_PROBE_CACHE:
                        del _IMAGE_PROBE_CACHE[next(iter(_IMAGE_PROBE_CACHE))]
                    _IMAGE_PROBE_CACHE[cache_key] = result
                return result
            raw = gray.tobytes()

        step = 2 if (w * h) > 90000 else 1
        ink_count = 0
        total_samples = 0
        edge_count = 0
        edge_pairs = 0

        for y in range(0, h, step):
            row_off = y * w
            prev_row_off = (y - step) * w if y >= step else -1
            for x in range(0, w, step):
                px = raw[row_off + x]
                total_samples += 1
                if px < 220:
                    ink_count += 1
                if x >= step:
                    edge_pairs += 1
                    if abs(px - raw[row_off + x - step]) >= 45:
                        edge_count += 1
                if prev_row_off >= 0:
                    edge_pairs += 1
                    if abs(px - raw[prev_row_off + x]) >= 45:
                        edge_count += 1

        if total_samples <= 0:
            result = (0, "")
        else:
            ink_ratio = ink_count / float(total_samples)
            edge_density = (edge_count / float(edge_pairs)) if edge_pairs > 0 else 0.0
            if ink_ratio >= 0.085 or edge_density >= 0.095:
                result = (25, f"图面极密(墨迹{ink_ratio * 100:.1f}%)")
            elif ink_ratio >= 0.045 or edge_density >= 0.050:
                result = (12, f"图面较密(墨迹{ink_ratio * 100:.1f}%)")
            else:
                result = (0, "")
        with _IMAGE_PROBE_CACHE_LOCK:
            while len(_IMAGE_PROBE_CACHE) >= _IMAGE_PROBE_CACHE_MAX and cache_key not in _IMAGE_PROBE_CACHE:
                del _IMAGE_PROBE_CACHE[next(iter(_IMAGE_PROBE_CACHE))]
            _IMAGE_PROBE_CACHE[cache_key] = result
        return result
    except Exception as exc:
        logger.debug("Image complexity probe skipped (%s): %s", image_path, exc)
        return 0, ""


def _parse_vector_summary_score(vector_summary: str) -> Tuple[int, List[str]]:
    text = (vector_summary or "").strip()
    if not text:
        return 0, []
    bonus = 0
    reasons: List[str] = []

    max_entities = 0
    for m in _ENTITY_COUNT_RE.finditer(text):
        raw_num = m.group(1) or m.group(2)
        if raw_num:
            try:
                max_entities = max(max_entities, int(raw_num))
            except ValueError:
                pass
    if max_entities >= 400:
        bonus += 20
        reasons.append(f"矢量{max_entities}项")
    elif max_entities >= 150:
        bonus += 15
        reasons.append(f"矢量{max_entities}项")

    if "spline" in text.lower():
        spline_cnt = 0
        for m in _SPLINE_COUNT_RE.finditer(text):
            raw_num = m.group(1) or m.group(2)
            if raw_num:
                try:
                    spline_cnt = max(spline_cnt, int(raw_num))
                except ValueError:
                    pass
        bonus += 15
        reasons.append(f"含样条{spline_cnt}条" if spline_cnt > 0 else "含样条曲线")

    return bonus, reasons


def assess_analyze_complexity(
    image_path: str = "",
    bom_hint: Optional[dict] = None,
    vector_summary: str = "",
    repair_feedback: str = "",
    previous_spec: Optional[BlueprintSpec] = None,
    probe_image: bool = True,
    rework_fail_count: int = 0,
) -> Tuple[int, ModelTier, List[str], bool]:
    """Deterministically score Stage-1 blueprint analysis complexity (0..100)."""
    hint = bom_hint if isinstance(bom_hint, dict) else {}
    path_str = str(image_path or "")
    file_name = os.path.basename(path_str.replace("\\", "/"))
    text_parts = [
        file_name,
        str(hint.get("drawing_number") or ""),
        str(hint.get("part_name") or ""),
        str(hint.get("material") or ""),
    ]
    combined_text = " ".join(p for p in text_parts if p.strip())

    score = 20
    reasons: List[str] = []

    crit_hits = _matched_keywords(combined_text, _ANALYZE_CRITICAL_HEAVY_KEYWORDS)
    heavy_hits = _matched_keywords(combined_text, _ANALYZE_HEAVY_KEYWORDS)
    if crit_hits:
        score += 45
        reasons.append(f"重型结构({','.join(crit_hits[:2])})")
    elif heavy_hits:
        score += 35
        reasons.append(f"复杂件({','.join(heavy_hits[:2])})")
    else:
        med_hits = _matched_keywords(combined_text, _ANALYZE_MEDIUM_KEYWORDS)
        if med_hits:
            score += 20
            reasons.append(f"中等件({','.join(med_hits[:2])})")

    simple_hits = _matched_keywords(combined_text, _ANALYZE_SIMPLE_KEYWORDS)
    if simple_hits and not crit_hits and not heavy_hits:
        score -= 15
        reasons.append(f"简单标准件({simple_hits[0]})")

    weight_kg = _parse_float(hint.get("weight_kg"))
    if weight_kg is not None:
        if weight_kg >= 50.0:
            score += 20
            reasons.append(f"大件{weight_kg:g}kg")
        elif weight_kg >= 10.0:
            score += 10
            reasons.append(f"较重{weight_kg:g}kg")

    m_sheet = _SHEET_SIZE_RE.search(file_name)
    if m_sheet:
        score += 15
        reasons.append(f"图幅{m_sheet.group(1).upper()}")

    if probe_image:
        img_bonus, img_reason = _probe_image_complexity(path_str)
        if img_bonus > 0:
            score += img_bonus
            if img_reason:
                reasons.append(img_reason)

    eff_vec = (vector_summary or str(hint.get("vector_summary") or "")).strip()
    vec_bonus, vec_reasons = _parse_vector_summary_score(eff_vec)
    if vec_bonus > 0:
        score += vec_bonus
        reasons.extend(vec_reasons)

    if previous_spec is not None:
        n_ann = len(previous_spec.drawing_annotations or [])
        if n_ann >= 40:
            score += 20
            reasons.append(f"前次标注{n_ann}项")
        elif n_ann >= 15:
            score += 10
            reasons.append(f"前次标注{n_ann}项")
        if previous_spec.category == "custom_script":
            score += 10
            reasons.append("异形脚本件")

    final_score = _clamp_score(score)
    if final_score < 45:
        tier: ModelTier = "fast"
    elif final_score <= 71:
        tier = "balanced"
    else:
        tier = "high"

    escalated = False
    if (repair_feedback or "").strip():
        tier = _escalate_tier(tier)
        escalated = True
        reasons.append("反馈重读升档")
    rw_fails = coerce_non_neg_int(rework_fail_count)
    if rw_fails >= 1:
        tier = "high"
        escalated = True
        reasons.append(f"顽固件返工失败×{rw_fails}直升高配")

    return final_score, tier, reasons, escalated


def assess_script_complexity(
    spec: BlueprintSpec,
    vector_summary: str = "",
    previous_error: str = "",
    previous_code: str = "",
    image_path: str = "",
    rework_fail_count: int = 0,
) -> Tuple[int, ModelTier, List[str], bool]:
    """Deterministically score Stage-2 SolidWorks custom script generation complexity (0..100)."""
    _ = previous_code
    _ = image_path
    score = 15
    reasons: List[str] = []

    n_ann = len(spec.drawing_annotations or [])
    if n_ann >= 50:
        score += 35
        reasons.append(f"标注{n_ann}项")
    elif n_ann >= 25:
        score += 24
        reasons.append(f"标注{n_ann}项")
    elif n_ann >= 13:
        score += 12
        reasons.append(f"标注{n_ann}项")
    elif n_ann <= 8:
        score -= 5

    summary_text = (spec.custom_geometry_summary or "").strip()
    summary_len = len(summary_text)
    if summary_len >= 450:
        score += 20
        reasons.append(f"描述长{summary_len}字")
    elif summary_len >= 200:
        score += 12
        reasons.append(f"描述{summary_len}字")
    elif summary_len >= 100:
        score += 5

    views = spec.drawing_views
    if views is not None:
        if views.need_section_aa:
            score += 14
            reasons.append("含A-A剖视")
        if views.need_top_view and views.need_side_view:
            score += 10
            reasons.append("多视图")

    sheet_size = str(spec.recommended_sheet_size or "").strip().upper()
    if sheet_size in ("A3", "A2", "A1", "A0"):
        score += 10
        reasons.append(f"{sheet_size}图幅")

    mf = spec.machining_features if isinstance(spec.machining_features, dict) else {}
    hole_cnt = _parse_float(mf.get("hole_count"))
    if hole_cnt is not None:
        if hole_cnt >= 12:
            score += 15
            reasons.append(f"孔{int(hole_cnt)}个")
        elif hole_cnt >= 5:
            score += 8
            reasons.append(f"孔{int(hole_cnt)}个")
    tapped_cnt = _parse_float(mf.get("tapped_count"))
    if tapped_cnt is not None and tapped_cnt >= 4:
        score += 10
        reasons.append(f"螺孔{int(tapped_cnt)}个")
    if mf.get("gear_teeth"):
        score += 15
        reasons.append("齿轮特征")
    blank_type = str(mf.get("blank_type") or "").strip()
    if blank_type and _BLANK_HEAVY_RE.search(blank_type):
        score += 12
        reasons.append(f"毛坯:{blank_type[:8]}")

    kw_text = f"{spec.part_name or ''} {summary_text}"
    heavy_hits = _matched_keywords(kw_text, _SCRIPT_HEAVY_KEYWORDS)
    if len(heavy_hits) >= 2:
        score += 30
        reasons.append(f"{','.join(heavy_hits[:3])}")
    elif len(heavy_hits) == 1:
        score += 18
        reasons.append(heavy_hits[0])

    simple_hits = _matched_keywords(kw_text, _SCRIPT_SIMPLE_KEYWORDS)
    if simple_hits and n_ann <= 12 and not heavy_hits:
        score -= 12
        reasons.append(f"简单特征({simple_hits[0]})")

    weight_kg = _parse_float(spec.blueprint_weight_kg)
    if weight_kg is not None:
        if weight_kg >= 50.0:
            score += 15
            reasons.append(f"重{weight_kg:g}kg")
        elif weight_kg >= 10.0:
            score += 6
            reasons.append(f"重{weight_kg:g}kg")

    vec_bonus, vec_reasons = _parse_vector_summary_score(vector_summary)
    if vec_bonus > 0:
        score += vec_bonus
        reasons.extend(vec_reasons)

    final_score = _clamp_score(score)
    if final_score < 35:
        tier: ModelTier = "fast"
    elif final_score <= 67:
        tier = "balanced"
    else:
        tier = "high"

    escalated = False
    if (previous_error or "").strip():
        tier = _escalate_tier(tier)
        escalated = True
        reasons.append("报错返工升档")
    rw_fails = coerce_non_neg_int(rework_fail_count)
    if rw_fails >= 1:
        tier = "high"
        escalated = True
        reasons.append(f"顽固件返工失败×{rw_fails}直升高配")

    return final_score, tier, reasons, escalated


_HIGH_TIER_MODEL_SUBSTRINGS: Tuple[str, ...] = (
    "neon-high",
    "carbon-high",
    "gpt-5.4",
    "opus",
)
_O3_MODEL_TOKEN_RE = re.compile(r"(?:^|[-_/:])o3(?:$|[-_/:])")


def _is_already_high_tier_model(engine: str, model: str) -> bool:
    """Return True if `model` is already at or above the high tier for `engine`."""
    m = (model or "").strip().lower()
    if not m:
        return False
    eng_key = (engine or "").strip().lower()
    if eng_key in _TIER_MODELS and m == _TIER_MODELS[eng_key]["high"].strip().lower():
        return True
    if _O3_MODEL_TOKEN_RE.search(m):
        return True
    return any(tok in m for tok in _HIGH_TIER_MODEL_SUBSTRINGS)


def resolve_stubborn_escalation_model(
    engine: str,
    configured_model: str,
    base_timeout_ms: int = 240000,
    *,
    rework_fail_count: int = 0,
    qa_repair_round: int = 0,
    is_local_openai: bool = False,
) -> Optional[Tuple[str, int, str]]:
    """Return `(target_model, timeout_ms, reason)` when a stubborn part should escalate per-task."""
    rw_fails = coerce_non_neg_int(rework_fail_count)
    qa_round = coerce_non_neg_int(qa_repair_round)
    if rw_fails < 1 and qa_round < 2:
        return None
    eng_key = (engine or "").strip().lower()
    if eng_key not in _TIER_MODELS:
        return None
    if eng_key == "openai_api" and is_local_openai:
        return None
    if _is_already_high_tier_model(eng_key, configured_model):
        return None
    target_model = resolve_model_for_tier(eng_key, "high")
    raw_base_ms = coerce_non_neg_int(base_timeout_ms)
    base_ms = raw_base_ms if raw_base_ms > 0 else 240000
    timeout_ms = max(base_ms, int(recommended_timeout_s_for_model(target_model, base_ms) * 1000))
    reason = f"返工后仍未通过×{rw_fails}" if rw_fails >= 1 else f"质检返工第{qa_round}轮"
    return target_model, timeout_ms, reason


def resolve_model_for_tier(engine: str, tier: str) -> str:
    """Map (engine, tier) to concrete model name."""
    eng_key = (engine or "").strip().lower()
    tier_key = (tier or "balanced").strip().lower()
    table = _TIER_MODELS.get(eng_key) or _TIER_MODELS["antigravity_cli"]
    return table.get(tier_key, table["balanced"])


def route_model_for_analyze(
    engine: str,
    base_timeout_ms: int = 240000,
    *,
    image_path: str = "",
    bom_hint: Optional[dict] = None,
    vector_summary: str = "",
    repair_feedback: str = "",
    previous_spec: Optional[BlueprintSpec] = None,
    probe_image: bool = True,
    rework_fail_count: int = 0,
) -> ModelRoutingDecision:
    """Compute Stage-1 routing decision including model name and timeout floor."""
    score, tier, reasons, escalated = assess_analyze_complexity(
        image_path=image_path,
        bom_hint=bom_hint,
        vector_summary=vector_summary,
        repair_feedback=repair_feedback,
        previous_spec=previous_spec,
        probe_image=probe_image,
        rework_fail_count=rework_fail_count,
    )
    model = resolve_model_for_tier(engine, tier)
    timeout_floor_s = recommended_timeout_s_for_model(model, base_timeout_ms)
    return ModelRoutingDecision(
        tier=tier,
        score=score,
        model=model,
        engine=(engine or "").strip(),
        stage="analyze",
        escalated=escalated,
        timeout_floor_s=timeout_floor_s,
        reasons=reasons,
    )


def route_model_for_script(
    engine: str,
    base_timeout_ms: int = 240000,
    *,
    spec: BlueprintSpec,
    vector_summary: str = "",
    previous_error: str = "",
    previous_code: str = "",
    image_path: str = "",
    rework_fail_count: int = 0,
) -> ModelRoutingDecision:
    """Compute Stage-2 routing decision including model name and timeout floor."""
    score, tier, reasons, escalated = assess_script_complexity(
        spec=spec,
        vector_summary=vector_summary,
        previous_error=previous_error,
        previous_code=previous_code,
        image_path=image_path,
        rework_fail_count=rework_fail_count,
    )
    model = resolve_model_for_tier(engine, tier)
    timeout_floor_s = recommended_timeout_s_for_model(model, base_timeout_ms)
    return ModelRoutingDecision(
        tier=tier,
        score=score,
        model=model,
        engine=(engine or "").strip(),
        stage="script",
        escalated=escalated,
        timeout_floor_s=timeout_floor_s,
        reasons=reasons,
    )
