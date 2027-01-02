"""Headless OpenAI-compatible HTTP API and Codex CLI blueprint/script/QA agents.

Strictly independent of PySide6/shiboken6 so this module can run inside headless
CLI/SaaS workers as well as the desktop GUI thread pool.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import weakref
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple, Type

try:
    import httpx  # type: ignore[import-not-found]
except ImportError:
    import httpx2 as httpx  # type: ignore[import-not-found]

from pydantic import BaseModel

from .antigravity_agent import (
    _detect_system_proxies,
    _kill_process_tree,
    _normalize_proxy_url,
    _scan_json_dicts,
    inline_json_schema,
)
from .config import AppConfig
from .model_router import (
    is_auto_model,
    recommended_timeout_s_for_model,
    resolve_model_for_tier,
    route_model_for_analyze,
    route_model_for_script,
)
from .gemini_agent import (
    BLUEPRINT_SYSTEM_PROMPT,
    CUSTOM_SCRIPT_SYSTEM_PROMPT,
    QA_SYSTEM_PROMPT,
)
from .image_utils import (
    compose_dual_3d_preview,
    compose_qa_comparison_sheet,
    image_to_base64_png,
    save_oriented_copy,
    save_part_region_crop,
)
from .defect_patch import build_script_patch_prompt
from .physics_validator import QA_CAD_SIMPLIFICATION_RULE
from .schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    QAReport,
    ScriptPatchResponse,
    TokenUsageStats,
    coerce_non_neg_float,
    coerce_non_neg_int,
)


logger = logging.getLogger(__name__)

_SUPPORTED_PROXY_SCHEMES: Tuple[str, ...] = ("http", "https", "socks5", "socks5h")
_LOOPBACK_NO_PROXY_HOSTS: Tuple[str, ...] = ("localhost", "127.0.0.1")
_PROXY_ENV_KEYS: Tuple[str, ...] = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)\S+")
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*['\"]?bearer\s+)\S+")
_CODEX_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_CODEX_SAFE_REL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CODEX_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
_CODEX_TELEMETRY_EVENT_TYPES: Set[str] = {
    "thread.started",
    "turn.started",
    "turn.completed",
    "turn.failed",
    "item.started",
    "item.updated",
    "item.completed",
    "usage",
    "error",
}


def _redact_secret(text: str, secret: str) -> str:
    """Scrub API keys and Authorization Bearer tokens from any error or log string."""
    out = str(text or "")
    cleaned_secret = (secret or "").strip()
    if cleaned_secret:
        out = out.replace(cleaned_secret, "[REDACTED]")
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


def _validate_proxy_url(proxy_url: str) -> str:
    """Normalize and validate an HTTP/HTTPS/SOCKS5 proxy URL."""
    normalized = _normalize_proxy_url(proxy_url)
    if not normalized:
        return ""
    parsed = urllib.parse.urlsplit(normalized)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SUPPORTED_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError(f"不支持的代理配置（仅支持 http/https/socks5/socks5h）：{normalized}")
    _ = parsed.port
    return normalized


def _resolve_proxy_url(cfg: AppConfig, target_base_url: str = "") -> Optional[str]:
    """Resolve outbound proxy URL; always bypasses proxy for local OpenAI endpoints."""
    if cfg.is_local_openai_base_url():
        return None

    cfg_proxy = _validate_proxy_url(cfg.http_proxy)
    if cfg_proxy:
        return cfg_proxy

    prefer_http = (target_base_url or "").strip().lower().startswith("http://")
    env_order = (
        ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        if prefer_http
        else ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )
    for key in env_order:
        raw_val = (os.environ.get(key) or "").strip()
        if raw_val:
            return _validate_proxy_url(raw_val)

    http_p, https_p = _detect_system_proxies(dict(os.environ))
    chosen = (http_p or https_p) if prefer_http else (https_p or http_p)
    if chosen:
        return _validate_proxy_url(chosen)

    try:
        sys_proxies = urllib.request.getproxies()
    except Exception:
        sys_proxies = {}
    if isinstance(sys_proxies, dict):
        lowered = {k.lower(): v for k, v in sys_proxies.items() if isinstance(k, str)}
        for k in ("all", "socks5", "socks5h"):
            raw = lowered.get(k)
            if isinstance(raw, str) and raw.strip():
                return _validate_proxy_url(raw)
    return None


def _build_chat_completions_url(base_url: str) -> str:
    """Append `/chat/completions` to base_url without duplicating it."""
    cleaned = base_url.strip().rstrip("/")
    if cleaned.lower().endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _is_response_format_rejected(status_code: int, body_text: str) -> bool:
    """Return True when an HTTP 400 body indicates `response_format` is unsupported."""
    if status_code != 400:
        return False
    low = (body_text or "").lower()
    return any(
        marker in low
        for marker in (
            "response_format",
            "json_object",
            "json mode",
            "structured output",
        )
    )


def _extract_content_text(content: object) -> str:
    """Normalize OpenAI message content (str or list of text blocks) into a string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _extract_json_dict(text: str) -> dict:
    """Extract a JSON object from raw JSON, fenced markdown blocks, or mixed output."""
    s = (text or "").strip()
    if not s:
        raise RuntimeError("模型返回空响应，无法解析 JSON。")
    if s.startswith("{"):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    fenced_dicts: List[dict] = []
    for fence in re.finditer(r"```(?:json)?\s*([\s\S]*?)\s*```", s, flags=re.IGNORECASE):
        fenced_dicts.extend(_scan_json_dicts(fence.group(1)))
    if fenced_dicts:
        return fenced_dicts[-1]
    dicts = _scan_json_dicts(s)
    if dicts:
        return dicts[-1]
    raise RuntimeError(f"无法解析模型返回的 JSON 内容：{s[:300]}")


def _pick_nested_int(mapping: object, *keys: str) -> int:
    if not isinstance(mapping, dict):
        return 0
    for key in keys:
        val = coerce_non_neg_int(mapping.get(key))
        if val > 0:
            return val
    return 0


def _extract_usage_dict(
    raw_usage: object,
    *,
    elapsed_sec: float,
    model_name: str,
    call_count: int = 1,
) -> TokenUsageStats:
    """Convert an OpenAI or Codex usage dict into a normalized `TokenUsageStats`."""
    safe_elapsed = round(coerce_non_neg_float(elapsed_sec), 3)
    if not isinstance(raw_usage, dict):
        return TokenUsageStats(
            call_count=call_count,
            duration_sec=safe_elapsed,
            model_used=model_name,
        )
    input_tokens = _pick_nested_int(raw_usage, "prompt_tokens", "input_tokens")
    output_tokens = _pick_nested_int(raw_usage, "completion_tokens", "output_tokens")

    thinking_tokens = (
        _pick_nested_int(raw_usage.get("completion_tokens_details"), "reasoning_tokens", "thinking_tokens")
        or _pick_nested_int(raw_usage.get("output_tokens_details"), "reasoning_tokens", "thinking_tokens")
        or _pick_nested_int(raw_usage, "reasoning_tokens", "thinking_tokens")
    )
    cache_read_tokens = (
        _pick_nested_int(raw_usage.get("prompt_tokens_details"), "cached_tokens", "cache_read_tokens")
        or _pick_nested_int(raw_usage.get("input_tokens_details"), "cached_tokens", "cache_read_tokens")
        or _pick_nested_int(raw_usage, "cached_input_tokens", "cache_read_tokens", "cached_tokens")
    )
    total_tokens = _pick_nested_int(raw_usage, "total_tokens")

    return TokenUsageStats(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thinking_tokens=thinking_tokens,
        cache_read_tokens=cache_read_tokens,
        total_tokens=total_tokens,
        call_count=call_count,
        duration_sec=safe_elapsed,
        model_used=model_name,
    )


def _schema_instruction(schema_cls: Type[BaseModel]) -> str:
    """Render an inline dereferenced JSON Schema block for strict structured output."""
    inlined = inline_json_schema(schema_cls.model_json_schema())
    compact = json.dumps(inlined, ensure_ascii=False, separators=(",", ":"))
    return (
        "\n\n请仅输出严格符合以下 JSON Schema 的纯 JSON 对象（不要包含 markdown 围栏或多余说明；"
        "未知或未用到的可选字段请直接省略，切勿传 null）：\n"
        f"{compact}"
    )


def _prepare_part_crop_file(
    image_path: Optional[str],
    dst_path: str,
    rot_deg: int,
    precomputed_crop_path: str = "",
    max_side: int = 2400,
) -> Optional[str]:
    """Save an oriented part-region crop PNG to `dst_path`, returning the path or None."""
    if precomputed_crop_path and os.path.isfile(precomputed_crop_path):
        try:
            save_oriented_copy(precomputed_crop_path, dst_path, rotation_cw_deg=rot_deg, max_side=max_side)
            if os.path.isfile(dst_path):
                return dst_path
        except Exception as exc:
            logger.debug("Precomputed part crop copy skipped (%s): %s", precomputed_crop_path, exc)
    if image_path and os.path.isfile(image_path):
        try:
            saved = save_part_region_crop(image_path, dst_path, rotation_cw_deg=rot_deg, max_side=max_side)
            if saved and os.path.isfile(saved):
                return saved
        except Exception as exc:
            logger.debug("Auto part-region crop skipped (%s): %s", image_path, exc)
    return None


def _build_analyze_user_prompt(
    *,
    bom_hint: Optional[dict],
    has_crop: bool,
    repair_feedback: str,
    previous_spec: Optional[BlueprintSpec],
) -> str:
    hint_lines: List[str] = []
    if bom_hint:
        hint_lines.append(
            f"BOM/CAD 参考信息（以图纸实标为准）：图号={bom_hint.get('drawing_number', '')}, "
            f"名称={bom_hint.get('part_name', '')}, 材料={bom_hint.get('material', '')}, "
            f"件数={bom_hint.get('qty', '')}, 净重={bom_hint.get('weight_kg', '')}kg。"
        )
        if bom_hint.get("vector_summary"):
            hint_lines.append(f"CAD 矢量解析摘要：{bom_hint['vector_summary']}")
        if bom_hint.get("dxf_path"):
            hint_lines.append(
                "注意：本图纸来自含矢量轮廓/样条曲线的 DWG/DXF 文件，如含复杂样条轮廓请选 category='custom_script'，"
                "后续建模脚本可直接调用 import_dxf_sketch 1:1 导入真实样条草图。"
            )
    if has_crop:
        hint_lines.append(
            "附图1为完整原图（用于读取标题栏、通用公差、工艺/技术要求及方向）；"
            "附图2为自动去除图框与标题栏后的高清放大零件主体视图（用于精准核对每个尺寸、公差、孔位与沟槽细节）。"
        )
    cleaned_feedback = (repair_feedback or "").strip()
    if cleaned_feedback:
        prev_json_block = (
            f"\n【上一次识图规格 JSON】：\n{previous_spec.model_dump_json(indent=2)}\n"
            if previous_spec is not None
            else ""
        )
        hint_lines.append(
            "\n【自检/视觉QA缺陷回灌 — 请逐像素重读修正】"
            f"{prev_json_block}"
            f"\n【物理自检/视觉QA偏差清单】：\n{cleaned_feedback}\n"
            "请重新逐像素核对去图框放大零件主体图上的每一个尺寸、公差、孔位/孔数、沟槽、台阶与轮廓特征，"
            "输出修正后的完整 BlueprintSpec JSON。"
            "若视觉 QA 指出的关键几何特征无法由 5 种参数化模板准确表达，请将 `category` 切换为 `custom_script`，"
            "并在 `custom_geometry_summary` 中详尽列出全部几何坐标与特征步骤。"
        )
    base_prompt = (
        "请完整、严谨地识别这张机械蓝图，提取标题栏信息和全部精确几何尺寸、公差、粗糙度与技术要求"
        "（可选附带 `machining_features` 机加工特征摘要），按 JSON Schema 输出结构化建模规格。\n" + "\n".join(hint_lines)
    )
    return base_prompt + _schema_instruction(BlueprintSpec)


def _build_script_user_prompt(
    *,
    spec: BlueprintSpec,
    has_full_img: bool,
    has_crop: bool,
    previous_error: str,
    previous_code: str,
    source_dxf_path: str,
    vector_summary: str,
) -> str:
    text_parts: List[str] = [
        "以下是零件的结构化规格 JSON：\n" + spec.model_dump_json(indent=2),
    ]
    if vector_summary.strip():
        text_parts.append(f"\nCAD 矢量解析摘要：{vector_summary}")
    if source_dxf_path:
        text_parts.append(
            f"\n提示：运行环境已提供 source_dxf_path=`{source_dxf_path}` 及函数 "
            "import_dxf_sketch(doc, source_dxf_path, plane='front', bbox_filter_mm=None, layer_include=None) "
            "可直接 1:1 导入 DXF/DWG 中的样条曲线(SPLINE)/圆弧/多段线到 SolidWorks 草图后再拉伸或旋转！"
        )
    if previous_error:
        if (previous_code or "").strip():
            text_parts.append(
                "\n上一次脚本执行失败，请修复报错并重新输出完整可执行的 python_code。\n"
                f"上一次代码：\n{previous_code}\n\n报错信息：\n{previous_error}"
            )
        else:
            text_parts.append(
                f"\n视觉QA复核修正要求：\n{previous_error}\n"
                "请结合上述视觉QA复核意见，生成在 SolidWorks 2016–2026 中准确建模的完整 Python 脚本。"
            )
    else:
        text_parts.append(
            "\n请生成在 SolidWorks 2016–2026 中准确建模的完整 Python 脚本，"
            "避免使用仅 SW 2020+/2021+ 可用的 API（如 `CreateMassProperty2`、`SaveAs3`、`SetDisplayMode4`、`FeatureCut4`、`HoleWizard6`），优先使用已提供的辅助函数或 SW 2016+ 通用 API（如 `FeatureExtrusion2`、`FeatureCut3`、`FeatureRevolve2`、`InsertRefPlane`）；"
            "注意 `extrude_boss(..., mid_plane=False)` 沿 `+Normal` 而盲孔切除默认沿 `-Normal`，"
            "通孔/通窗优先使用 `extrude_cut_through_all`，`extrude_cut_blind` 已内置 `allow_auto_flip=True` 自动翻转重试；"
            "并同步输出完整的 `drawing_annotations`（匹配原蓝图标注总数）与 `drawing_views`。"
        )

    if has_full_img and has_crop:
        text_parts.append("\n附图1为完整图纸，附图2为放大后的去图框零件主体视图，请对照核准几何细节。")
    elif has_full_img:
        text_parts.append("\n附图为原始蓝图，请对照核准几何细节。")
    elif has_crop:
        text_parts.append("\n附图为放大后的去图框零件主体视图，请对照核准几何细节。")

    return "\n".join(text_parts) + _schema_instruction(CustomScriptResponse)


def _build_qa_composite_prompt(
    *,
    has_drw: bool,
    has_3d: bool,
    spec: Optional[BlueprintSpec],
    has_dual_3d: bool = False,
    qa_context: str = "",
) -> str:
    panel_descs: List[str] = [
        "- `1. Original Full Blueprint`：原始完整蓝图（核对总貌、标题栏与技术要求）",
        "- `2. Original Part-Entity Zoom`（如有）：原始去图框放大零件主体图（高分辨率核对原图几何细节、孔槽与尺寸公差）",
    ]
    if has_drw:
        panel_descs.append("- `3. SolidWorks Generated GB Drawing`：SolidWorks 生成的新国标 2D 工程图")
    if has_dual_3d:
        panel_descs.append("- `4. SolidWorks 3D Dual-Angle (Front | Back)`：SolidWorks 双角度 3D 预览（左主视 | 右背面）")
    elif has_3d:
        panel_descs.append("- `4. SolidWorks 3D Model Preview`：SolidWorks 生成的 3D 实体等轴测预览图")
    ctx = (
        f"\n参考规格：图号 {spec.drawing_number}，名称 {spec.part_name}，材料 {spec.material}，重量 {spec.blueprint_weight_kg}kg。"
        if spec is not None
        else ""
    )
    qa_ctx_block = f"\n{qa_context.strip()}" if (qa_context or "").strip() else ""
    prompt = (
        "请仔细审查附图中的多宫格视觉对比拼图（各面板顶部深色标题栏标明了来源），"
        "同时核对 3D 实体几何造型与 2D 国标工程图精度：\n"
        + "\n".join(panel_descs)
        + ctx
        + "\n审查要求：务必同时检查正面与背面两个 3D 视角（如提供）后再判定任何孔、止口、台阶或凹槽是否缺失；"
        "请勿因缩放失真误读原始蓝图数字。"
        f"\n{QA_CAD_SIMPLIFICATION_RULE}"
        "\n请同步填写 `geometry_3d_score`（仅评 3D 几何）、`drawing_2d_score`（仅评 2D 视图/标注/公差/标题栏）、"
        "`orig_dim_count`（原蓝图标注总数估算）、`gen_dim_count`（SW 生成工程图已标出总数，留意漏标数量），"
        "并为每条 `issues` 标注 `category`（`geometry_3d` / `drawing_2d` / `title_block`）。"
        "\n对于每条 `critical` 或 `warning` 缺陷，请同时填写 `defect_type`（`missing_feature` / `wrong_dimension` / `missing_annotation` / `layout_overlap`）。"
        "\n由于当前为多宫格拼接图回退模式（整图坐标不对应单一扶正原图/工程图坐标系），"
        "请将 `bbox_orig` 与 `bbox_gen` 留空（`null`），切勿填写面板局部坐标（独立多图模式将自动提供精确框选定位）。"
        + qa_ctx_block
    )
    return prompt + _schema_instruction(QAReport)


def _build_qa_multi_image_prompt(
    *,
    has_crop: bool,
    has_drw: bool,
    has_3d: bool,
    spec: Optional[BlueprintSpec],
    has_dual_3d: bool = False,
    has_separate_back_3d: bool = False,
    qa_context: str = "",
) -> str:
    img_descs: List[str] = ["图片1：原始完整机械蓝图（参考标准）"]
    idx = 2
    if has_crop:
        img_descs.append(f"图片{idx}：原始去图框放大零件主体图（高清几何与尺寸细节）")
        idx += 1
    if has_drw:
        img_descs.append(f"图片{idx}：SolidWorks 生成的新国标 2D 工程图")
        idx += 1
    if has_dual_3d:
        img_descs.append(f"图片{idx}：SolidWorks 双角度 3D 实体预览图（左：主视角 | 右：背面视角）")
        idx += 1
    else:
        if has_3d:
            img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体主视角预览图")
            idx += 1
        if has_separate_back_3d:
            img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体背面视角预览图")
            idx += 1
    ctx = (
        f"\n参考规格：图号 {spec.drawing_number}，名称 {spec.part_name}，材料 {spec.material}，重量 {spec.blueprint_weight_kg}kg。"
        if spec is not None
        else ""
    )
    qa_ctx_block = f"\n{qa_context.strip()}" if (qa_context or "").strip() else ""
    prompt = (
        "请对比以下高分辨率独立图片，同时审查 3D 实体几何造型与 2D 国标工程图精度：\n"
        + "\n".join(f"- {d}" for d in img_descs)
        + ctx
        + "\n审查要求：务必同时检查正面与背面两个 3D 视角（如提供）后再判定任何孔、止口、台阶或凹槽是否缺失；"
        "请直接在高清原图上确认尺寸数字，避免因缩放失真误读原始蓝图。"
        f"\n{QA_CAD_SIMPLIFICATION_RULE}"
        "\n请同步填写 `geometry_3d_score`（仅评 3D 几何）、`drawing_2d_score`（仅评 2D 视图/标注/公差/标题栏）、"
        "`orig_dim_count`（原蓝图标注总数估算）、`gen_dim_count`（SW 生成工程图已标出总数，留意漏标数量），"
        "并为每条 `issues` 标注 `category`（`geometry_3d` / `drawing_2d` / `title_block`）。"
        "\n对于每条 `critical` 或 `warning` 缺陷，请同时填写："
        "`defect_type`（`missing_feature` / `wrong_dimension` / `missing_annotation` / `layout_overlap`），"
        "`bbox_orig`（严格基于【图片1：扶正后完整原始蓝图】的缺陷区域归一化坐标 `[y1, x1, y2, x2]`，范围 0-1000，切勿使用放大裁剪图坐标），"
        "以及 `bbox_gen`（如缺陷在 SW 生成工程图中可见，给出其归一化坐标 `[y1, x1, y2, x2]`，范围 0-1000）。"
        + qa_ctx_block
    )
    return prompt + _schema_instruction(QAReport)


def _validate_qa_preview_inputs(
    generated_drw_png_path: str,
    generated_3d_png_path: str,
    generated_3d_back_png_path: str = "",
) -> Tuple[bool, bool]:
    has_drw = bool(generated_drw_png_path and os.path.isfile(generated_drw_png_path))
    has_3d = bool(generated_3d_png_path and os.path.isfile(generated_3d_png_path))
    if has_drw and has_3d:
        if os.path.normcase(os.path.abspath(generated_3d_png_path)) == os.path.normcase(
            os.path.abspath(generated_drw_png_path)
        ):
            has_3d = False
    has_3d_back = _has_distinct_3d_back(
        generated_drw_png_path, generated_3d_png_path, generated_3d_back_png_path, has_drw, has_3d
    )
    if not has_drw and not has_3d and not has_3d_back:
        raise FileNotFoundError("视觉 QA 缺少可用的 SolidWorks 生成预览图（工程图与 3D 预览均不存在）。")
    return has_drw, has_3d


def _has_distinct_3d_back(
    generated_drw_png_path: str,
    generated_3d_png_path: str,
    generated_3d_back_png_path: str,
    has_drw: bool,
    has_3d: bool,
) -> bool:
    if not (generated_3d_back_png_path and os.path.isfile(generated_3d_back_png_path)):
        return False
    norm_back = os.path.normcase(os.path.abspath(generated_3d_back_png_path))
    if has_drw and norm_back == os.path.normcase(os.path.abspath(generated_drw_png_path)):
        return False
    if has_3d and norm_back == os.path.normcase(os.path.abspath(generated_3d_png_path)):
        return False
    return True


class OpenAICompatibleAgent:
    """OpenAI / GPT compatible Chat Completions multimodal agent (official, relay, or local Ollama/vLLM)."""

    def __init__(self, cfg: AppConfig, ignore_global_cancel: bool = False) -> None:
        self.cfg = cfg
        self._ignore_global_cancel = bool(ignore_global_cancel)
        self._usage_lock = threading.Lock()
        self._accumulated_usage = TokenUsageStats()

    @property
    def last_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            return self._accumulated_usage.model_copy()

    def drain_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            snap = self._accumulated_usage.model_copy()
            self._accumulated_usage = TokenUsageStats()
            return snap

    def consume_usage(self) -> TokenUsageStats:
        return self.drain_usage()

    def _record_usage(self, call_usage: Optional[TokenUsageStats]) -> None:
        if call_usage is None or not call_usage.has_usage():
            return
        with self._usage_lock:
            self._accumulated_usage = self._accumulated_usage.merged(call_usage)

    def _model_for_analyze(self) -> str:
        return self.cfg.openai_model.strip() or "gpt-5.4"

    def _model_for_script(self) -> str:
        return self.cfg.openai_script_model.strip() or self._model_for_analyze()

    def _model_for_qa(self) -> str:
        raw = self.cfg.openai_qa_model.strip() or self._model_for_analyze()
        if is_auto_model(raw):
            return resolve_model_for_tier("openai_api", "fast")
        return raw

    @staticmethod
    def _check_cancelled(cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("任务已被用户取消。")

    @staticmethod
    def _extract_error_detail(resp: object) -> str:
        try:
            body = resp.json()  # type: ignore[attr-defined]
        except Exception:
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                parts = [
                    str(err.get(k)).strip()
                    for k in ("code", "type", "message")
                    if err.get(k)
                ]
                if parts:
                    return " | ".join(parts)
            elif isinstance(err, str) and err.strip():
                return err.strip()
        raw_text = str(getattr(resp, "text", "") or "").strip()
        return raw_text[:400]

    def _post_chat_json(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        image_pairs: Sequence[Tuple[str, str]],
        cancel_event: Optional[threading.Event] = None,
    ) -> dict:
        self._check_cancelled(cancel_event)
        base_url = self.cfg.resolve_openai_base_url()
        is_local = self.cfg.is_local_openai_base_url()
        api_key = self.cfg.resolve_openai_api_key()
        if not api_key and not is_local:
            raise ValueError(
                "未配置 OpenAI / GPT API Key，请先在【设置】填写 API Key 或设置环境变量 OPENAI_API_KEY"
                "（本地服务如 http://localhost:11434/v1 可免填）。"
            )

        endpoint = _build_chat_completions_url(base_url)
        proxy_url = _resolve_proxy_url(self.cfg, target_base_url=base_url)
        timeout_s = max(30.0, float(self.cfg.timeout_ms) / 1000.0)

        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        user_content: List[dict] = [{"type": "text", "text": user_prompt}]
        for b64, mime in image_pairs:
            user_content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime};base64,{b64}",
                        "detail": "high",
                    },
                }
            )

        payload: Dict[str, object] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
        }

        try:
            client_cm = httpx.Client(timeout=timeout_s, proxy=proxy_url, trust_env=False)
        except ImportError as exc:
            if (proxy_url and proxy_url.lower().startswith(("socks5://", "socks5h://"))) or (
                "socks" in str(exc).lower()
            ):
                raise RuntimeError(
                    f"检测到 SOCKS5 代理 ({proxy_url or self.cfg.http_proxy})，但当前 Python 环境缺少 `socksio` 依赖。"
                    "请执行 `pip install socksio` 或改用 HTTP 代理（如 http://127.0.0.1:7890）。"
                ) from None
            raise

        t0 = time.monotonic()
        try:
            with client_cm as client:
                self._check_cancelled(cancel_event)
                resp = client.post(endpoint, headers=headers, json=payload)
                if _is_response_format_rejected(getattr(resp, "status_code", 0), str(getattr(resp, "text", "") or "")):
                    self._check_cancelled(cancel_event)
                    retry_payload = dict(payload)
                    retry_payload.pop("response_format", None)
                    resp = client.post(endpoint, headers=headers, json=retry_payload)
        except RuntimeError as exc:
            if "任务已被用户取消" in str(exc):
                raise
            safe_msg = _redact_secret(f"OpenAI API 请求异常: {exc}", api_key)
            raise RuntimeError(safe_msg) from None
        except Exception as exc:
            safe_msg = _redact_secret(f"OpenAI API 网络/请求异常: {exc}", api_key)
            raise RuntimeError(safe_msg) from None

        elapsed_s = time.monotonic() - t0
        self._check_cancelled(cancel_event)

        status_code = int(getattr(resp, "status_code", 0) or 0)
        if status_code >= 400:
            detail = self._extract_error_detail(resp)
            safe_detail = _redact_secret(detail, api_key)
            if status_code == 429 or "insufficient_quota" in safe_detail.lower() or "rate_limit_exceeded" in safe_detail.lower():
                raise RuntimeError(
                    f"OpenAI API 配额/限流受限 (HTTP {status_code}): {safe_detail or 'rate_limit_exceeded'}"
                )
            raise RuntimeError(f"OpenAI API 请求失败 (HTTP {status_code}): {safe_detail}")

        try:
            resp_data = resp.json()
        except Exception as exc:
            raw_snippet = _redact_secret(str(getattr(resp, "text", "") or "")[:300], api_key)
            raise RuntimeError(f"OpenAI API 返回非 JSON 响应: {raw_snippet} ({exc})") from None

        if isinstance(resp_data, dict) and resp_data.get("error") and not resp_data.get("choices"):
            safe_detail = _redact_secret(self._extract_error_detail(resp), api_key)
            raise RuntimeError(f"OpenAI API 返回错误: {safe_detail}")

        self._record_usage(
            _extract_usage_dict(
                resp_data.get("usage") if isinstance(resp_data, dict) else None,
                elapsed_sec=elapsed_s,
                model_name=model,
            )
        )

        choices = resp_data.get("choices") if isinstance(resp_data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("OpenAI API 响应缺少有效 choices 内容。")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content_text = _extract_content_text(message.get("content") if isinstance(message, dict) else "")
        if not content_text.strip():
            raise RuntimeError("OpenAI API 返回空消息内容。")
        return _extract_json_dict(content_text)

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb: Optional[Callable[[str], None]] = None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[BlueprintSpec, int]:
        applied_rot = current_rotation_deg % 360
        precomputed_crop = str((bom_hint or {}).get("part_crop_path") or "")
        raw_model = self._model_for_analyze()
        if is_auto_model(raw_model):
            decision = route_model_for_analyze(
                "openai_api",
                self.cfg.timeout_ms,
                image_path=image_path,
                bom_hint=bom_hint,
                vector_summary=str((bom_hint or {}).get("vector_summary") or ""),
                repair_feedback=repair_feedback,
                previous_spec=previous_spec,
            )
            model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model

        def _call_once(rot_deg: int, stage: str) -> BlueprintSpec:
            self._check_cancelled(cancel_event)
            if progress_cb:
                progress_cb(stage)
            tmp_dir = tempfile.mkdtemp(prefix="bp2sw_oai_crop_")
            try:
                crop_path = _prepare_part_crop_file(
                    image_path,
                    str(Path(tmp_dir) / "part_crop.png"),
                    rot_deg=rot_deg,
                    precomputed_crop_path=precomputed_crop,
                    max_side=2400,
                )
                image_pairs: List[Tuple[str, str]] = [
                    image_to_base64_png(image_path, rotation_cw_deg=rot_deg, max_side=2400)
                ]
                if crop_path and os.path.isfile(crop_path):
                    image_pairs.append(image_to_base64_png(crop_path, rotation_cw_deg=0, max_side=2400))
                user_prompt = _build_analyze_user_prompt(
                    bom_hint=bom_hint,
                    has_crop=len(image_pairs) >= 2,
                    repair_feedback=repair_feedback,
                    previous_spec=previous_spec,
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

            data = self._post_chat_json(
                model=model,
                system_prompt=BLUEPRINT_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                image_pairs=image_pairs,
                cancel_event=cancel_event,
            )
            return BlueprintSpec.model_validate(data)

        first_stage = (
            "GPT根据自检/QA反馈重读修正蓝图尺寸中..."
            if (repair_feedback or "").strip()
            else "GPT读取蓝图尺寸中..."
        )
        spec = _call_once(applied_rot, first_stage)

        if auto_retry_upright and spec.rotation_needed_deg in (90, 180, 270):
            self._check_cancelled(cancel_event)
            rot_delta = spec.rotation_needed_deg
            applied_rot = (applied_rot + rot_delta) % 360
            spec = _call_once(applied_rot, f"自动扶正{rot_delta}°后二次精读...")
            spec.rotation_needed_deg = 0

        return spec, applied_rot

    def generate_custom_sw_script(
        self,
        spec: BlueprintSpec,
        image_path: str = "",
        rotation_deg: int = 0,
        previous_error: str = "",
        previous_code: str = "",
        source_dxf_path: str = "",
        vector_summary: str = "",
        part_crop_path: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CustomScriptResponse:
        self._check_cancelled(cancel_event)
        if progress_cb:
            progress_cb("生成异形件SW脚本中..." if not previous_error else "自动修复SW脚本中...")

        raw_model = self._model_for_script()
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "openai_api",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_error,
                previous_code=previous_code,
                image_path=image_path or "",
            )
            model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model
        image_pairs: List[Tuple[str, str]] = []
        has_full_img = False
        has_crop = False
        tmp_dir = tempfile.mkdtemp(prefix="bp2sw_oai_scr_")
        try:
            if image_path and os.path.isfile(image_path):
                image_pairs.append(image_to_base64_png(image_path, rotation_cw_deg=rotation_deg, max_side=2000))
                has_full_img = True
            crop_file = _prepare_part_crop_file(
                image_path if (image_path and os.path.isfile(image_path)) else None,
                str(Path(tmp_dir) / "part_crop.png"),
                rot_deg=rotation_deg,
                precomputed_crop_path=part_crop_path,
                max_side=2000,
            )
            if crop_file and os.path.isfile(crop_file):
                image_pairs.append(image_to_base64_png(crop_file, rotation_cw_deg=0, max_side=2000))
                has_crop = True
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        user_prompt = _build_script_user_prompt(
            spec=spec,
            has_full_img=has_full_img,
            has_crop=has_crop,
            previous_error=previous_error,
            previous_code=previous_code,
            source_dxf_path=source_dxf_path,
            vector_summary=vector_summary,
        )
        data = self._post_chat_json(
            model=model,
            system_prompt=CUSTOM_SCRIPT_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            image_pairs=image_pairs,
            cancel_event=cancel_event,
        )
        return CustomScriptResponse.model_validate(data)

    def patch_custom_sw_script(
        self,
        spec: BlueprintSpec,
        base_script: str,
        defect_instructions: str,
        *,
        overview_image_path: str = "",
        crop_image_paths: Sequence[str] = (),
        crop_labels: Sequence[str] = (),
        source_dxf_path: str = "",
        vector_summary: str = "",
        previous_patch_error: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ScriptPatchResponse:
        self._check_cancelled(cancel_event)
        if progress_cb:
            progress_cb("生成局部增量补丁脚本中...")

        raw_model = self._model_for_script()
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "openai_api",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_patch_error or defect_instructions,
                previous_code=base_script,
                image_path=overview_image_path or "",
            )
            model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model

        image_pairs: List[Tuple[str, str]] = []
        has_overview = False
        if overview_image_path and os.path.isfile(overview_image_path):
            image_pairs.append(image_to_base64_png(overview_image_path, rotation_cw_deg=0, max_side=1600))
            has_overview = True
        used_labels: List[str] = []
        for idx, cp in enumerate(crop_image_paths):
            if cp and os.path.isfile(cp):
                image_pairs.append(image_to_base64_png(cp, rotation_cw_deg=0, max_side=1200))
                used_labels.append(crop_labels[idx] if idx < len(crop_labels) else f"局部图#{idx + 1}")

        user_prompt = build_script_patch_prompt(
            spec=spec,
            base_script=base_script,
            defect_instructions=defect_instructions,
            has_overview=has_overview,
            crop_labels=used_labels,
            source_dxf_path=source_dxf_path,
            vector_summary=vector_summary,
            previous_patch_error=previous_patch_error,
        ) + _schema_instruction(ScriptPatchResponse)
        data = self._post_chat_json(
            model=model,
            system_prompt=CUSTOM_SCRIPT_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            image_pairs=image_pairs,
            cancel_event=cancel_event,
        )
        return ScriptPatchResponse.model_validate(data)

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        generated_3d_png_path: str = "",
        part_crop_path: str = "",
        cancel_event: Optional[threading.Event] = None,
        generated_3d_back_png_path: str = "",
        qa_context: str = "",
    ) -> QAReport:
        self._check_cancelled(cancel_event)
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        has_drw, has_3d = _validate_qa_preview_inputs(
            generated_drw_png_path, generated_3d_png_path, generated_3d_back_png_path
        )
        has_3d_back = _has_distinct_3d_back(
            generated_drw_png_path, generated_3d_png_path, generated_3d_back_png_path, has_drw, has_3d
        )
        model = self._model_for_qa()

        tmp_dir = tempfile.mkdtemp(prefix="bp2sw_oai_qa_")
        image_pairs: List[Tuple[str, str]] = []
        multi_ready = False
        try:
            # Prefer separate high-resolution images; fall back to composite sheet only on failure
            try:
                image_pairs.append(image_to_base64_png(orig_image_path, rotation_cw_deg=orig_rotation_deg, max_side=2000))
                crop_file = _prepare_part_crop_file(
                    orig_image_path,
                    str(Path(tmp_dir) / "part_crop.png"),
                    rot_deg=orig_rotation_deg,
                    precomputed_crop_path=part_crop_path,
                    max_side=2000,
                )
                has_crop = bool(crop_file and os.path.isfile(crop_file))
                if has_crop and crop_file:
                    image_pairs.append(image_to_base64_png(crop_file, rotation_cw_deg=0, max_side=2000))
                if has_drw:
                    image_pairs.append(image_to_base64_png(generated_drw_png_path, rotation_cw_deg=0, max_side=2000))
                has_dual_3d = False
                has_sep_back = False
                if has_3d and has_3d_back:
                    dual_path = str(Path(tmp_dir) / "dual_3d.png")
                    try:
                        compose_dual_3d_preview(generated_3d_png_path, generated_3d_back_png_path, dual_path)
                        image_pairs.append(image_to_base64_png(dual_path, rotation_cw_deg=0, max_side=2400))
                        has_dual_3d = True
                    except Exception as exc:
                        logger.debug("OpenAI dual 3D preview compose failed, sending separately: %s", exc)
                        image_pairs.append(image_to_base64_png(generated_3d_png_path, rotation_cw_deg=0, max_side=2000))
                        image_pairs.append(image_to_base64_png(generated_3d_back_png_path, rotation_cw_deg=0, max_side=2000))
                        has_sep_back = True
                elif has_3d:
                    image_pairs.append(image_to_base64_png(generated_3d_png_path, rotation_cw_deg=0, max_side=2000))
                elif has_3d_back:
                    image_pairs.append(image_to_base64_png(generated_3d_back_png_path, rotation_cw_deg=0, max_side=2000))
                    has_sep_back = True
                user_prompt = _build_qa_multi_image_prompt(
                    has_crop=has_crop,
                    has_drw=has_drw,
                    has_3d=has_3d,
                    spec=spec,
                    has_dual_3d=has_dual_3d,
                    has_separate_back_3d=has_sep_back,
                    qa_context=qa_context,
                )
                multi_ready = True
            except Exception as exc:
                logger.debug("OpenAI QA multi-image prep failed, falling back to composite sheet: %s", exc)
                image_pairs = []
                multi_ready = False

            if not multi_ready:
                sheet_path = str(Path(tmp_dir) / "qa_sheet.png")
                compose_qa_comparison_sheet(
                    orig_image_path=orig_image_path,
                    orig_rotation_deg=orig_rotation_deg,
                    generated_drw_png_path=generated_drw_png_path if has_drw else "",
                    dst_path=sheet_path,
                    part_crop_path=part_crop_path,
                    generated_3d_png_path=generated_3d_png_path if has_3d else "",
                    generated_3d_back_png_path=generated_3d_back_png_path if has_3d_back else "",
                )
                image_pairs.append(image_to_base64_png(sheet_path, rotation_cw_deg=0, max_side=2600))
                user_prompt = _build_qa_composite_prompt(
                    has_drw=has_drw,
                    has_3d=(has_3d or has_3d_back),
                    spec=spec,
                    has_dual_3d=(has_3d and has_3d_back),
                    qa_context=qa_context,
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        data = self._post_chat_json(
            model=model,
            system_prompt=QA_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            image_pairs=image_pairs,
            cancel_event=cancel_event,
        )
        return QAReport.model_validate(data)


def _parse_codex_ndjson_usage(
    stdout_text: str,
    *,
    elapsed_sec: float,
    model_name: str,
) -> TokenUsageStats:
    """Aggregate token usage from Codex CLI `--json` NDJSON events."""
    acc = TokenUsageStats()
    found_any = False
    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        usage_obj: Optional[dict] = None
        if isinstance(ev.get("usage"), dict):
            usage_obj = ev["usage"]
        elif isinstance(ev.get("response"), dict) and isinstance(ev["response"].get("usage"), dict):
            usage_obj = ev["response"]["usage"]
        elif str(ev.get("type") or "").lower() == "usage":
            usage_obj = ev
        if usage_obj is not None:
            part = _extract_usage_dict(usage_obj, elapsed_sec=0.0, model_name=model_name, call_count=0)
            acc = acc.merged(part)
            found_any = True

    safe_elapsed = round(coerce_non_neg_float(elapsed_sec), 3)
    if found_any:
        return acc.model_copy(
            update={
                "call_count": 1,
                "duration_sec": safe_elapsed,
                "model_used": model_name,
            }
        )
    return TokenUsageStats(
        call_count=1,
        duration_sec=safe_elapsed,
        model_used=model_name,
    )


def _extract_codex_stdout_payload(stdout_text: str) -> dict:
    """Fallback JSON payload extractor from Codex CLI `--json` NDJSON stdout."""
    candidate_texts: List[str] = []
    non_telemetry_dicts: List[dict] = []
    saw_telemetry = False

    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue

        ev_type = str(ev.get("type") or "").strip().lower()
        if ev_type in _CODEX_TELEMETRY_EVENT_TYPES:
            saw_telemetry = True
        item = ev.get("item")
        if isinstance(item, dict):
            for key in ("text", "message", "output", "result"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    candidate_texts.append(val)
            if "content" in item:
                txt = _extract_content_text(item.get("content"))
                if txt.strip():
                    candidate_texts.append(txt)

        for key in ("text", "message", "response", "output", "result", "structured_output"):
            val = ev.get(key)
            if isinstance(val, str) and val.strip():
                candidate_texts.append(val)
            elif isinstance(val, dict) and key in ("structured_output", "result", "output"):
                non_telemetry_dicts.append(val)

        if not ev_type or ev_type not in _CODEX_TELEMETRY_EVENT_TYPES:
            non_telemetry_dicts.append(ev)

    for text_cand in reversed(candidate_texts):
        try:
            return _extract_json_dict(text_cand)
        except RuntimeError:
            continue

    if non_telemetry_dicts:
        return non_telemetry_dicts[-1]

    if saw_telemetry:
        raise RuntimeError("Codex CLI 返回空结构化响应（未生成有效 JSON 结果）。")

    return _extract_json_dict(stdout_text)


def _extract_codex_error_detail(stdout_text: str, stderr_text: str) -> str:
    """Extract concise human-readable error context from Codex stderr/NDJSON stdout."""
    err_lines: List[str] = []
    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").lower()
        if ev_type in ("error", "turn.failed"):
            err_field = ev.get("error")
            if isinstance(err_field, dict) and err_field.get("message"):
                err_lines.append(str(err_field["message"]))
            elif ev.get("message"):
                err_lines.append(str(ev["message"]))
    stderr_clean = (stderr_text or "").strip()
    if stderr_clean:
        err_lines.append(stderr_clean)
    if err_lines:
        return " | ".join(err_lines)[:500]
    return (stdout_text or "").strip()[:500]


class CodexCLIAgent:
    """OpenAI Codex CLI (`codex exec --sandbox read-only --json -o <file>`) headless runner."""

    _proc_lock = threading.Lock()
    _active_procs: Set[subprocess.Popen] = set()
    _procs_by_cancel_id: Dict[int, Tuple[weakref.ref[threading.Event], Set[subprocess.Popen]]] = {}
    _cancel_event = threading.Event()

    def __init__(self, cfg: AppConfig, ignore_global_cancel: bool = False) -> None:
        self.cfg = cfg
        self._ignore_global_cancel = bool(ignore_global_cancel)
        self._usage_lock = threading.Lock()
        self._accumulated_usage = TokenUsageStats()

    @property
    def last_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            return self._accumulated_usage.model_copy()

    def drain_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            snap = self._accumulated_usage.model_copy()
            self._accumulated_usage = TokenUsageStats()
            return snap

    def consume_usage(self) -> TokenUsageStats:
        return self.drain_usage()

    def _record_usage(self, call_usage: Optional[TokenUsageStats]) -> None:
        if call_usage is None or not call_usage.has_usage():
            return
        with self._usage_lock:
            self._accumulated_usage = self._accumulated_usage.merged(call_usage)

    @classmethod
    def reset_cancel(cls) -> None:
        cls._cancel_event.clear()

    @classmethod
    def is_cancelled(cls) -> bool:
        return cls._cancel_event.is_set()

    @classmethod
    def _register_proc_locked(
        cls,
        proc: subprocess.Popen,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        cls._active_procs.add(proc)
        if cancel_event is not None:
            dead_keys = [k for k, (ref, procs) in cls._procs_by_cancel_id.items() if ref() is None or not procs]
            for dk in dead_keys:
                cls._procs_by_cancel_id.pop(dk, None)
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            if bucket is None or bucket[0]() is not cancel_event:
                cls._procs_by_cancel_id[ev_id] = (weakref.ref(cancel_event), {proc})
            else:
                bucket[1].add(proc)

    @classmethod
    def _unregister_proc_locked(
        cls,
        proc: subprocess.Popen,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        cls._active_procs.discard(proc)
        if cancel_event is not None:
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            if bucket is not None:
                ev_obj = bucket[0]()
                if ev_obj is cancel_event:
                    bucket[1].discard(proc)
                    if not bucket[1]:
                        cls._procs_by_cancel_id.pop(ev_id, None)
                elif ev_obj is None:
                    cls._procs_by_cancel_id.pop(ev_id, None)
        else:
            empty_keys: List[int] = []
            for k, (ref, procs) in cls._procs_by_cancel_id.items():
                procs.discard(proc)
                if ref() is None or not procs:
                    empty_keys.append(k)
            for ek in empty_keys:
                cls._procs_by_cancel_id.pop(ek, None)

    @classmethod
    def _terminate_procs(cls, procs: List[subprocess.Popen], *, blocking: bool) -> None:
        if not procs:
            return
        if len(procs) == 1 and blocking:
            _kill_process_tree(procs[0])
            return

        def _kill_one(proc: subprocess.Popen) -> None:
            try:
                _kill_process_tree(proc)
            except Exception as exc:
                logger.debug("Background codex process termination skipped: %s", exc)

        threads: List[threading.Thread] = []
        for p in procs:
            th = threading.Thread(
                target=_kill_one,
                args=(p,),
                name="KillCodexProc",
                daemon=True,
            )
            th.start()
            threads.append(th)
        if blocking:
            for th in threads:
                th.join(timeout=6.0)

    @classmethod
    def cancel_for_event(cls, cancel_event: Optional[threading.Event], blocking: bool = False) -> None:
        """Terminate only in-flight Codex CLI subprocesses registered for the exact `cancel_event`."""
        if cancel_event is None:
            return
        cancel_event.set()
        with cls._proc_lock:
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            procs: List[subprocess.Popen] = []
            if bucket is not None:
                if bucket[0]() is cancel_event:
                    cls._procs_by_cancel_id.pop(ev_id, None)
                    procs = list(bucket[1])
                    for p in procs:
                        cls._active_procs.discard(p)
                elif bucket[0]() is None:
                    cls._procs_by_cancel_id.pop(ev_id, None)
        cls._terminate_procs(procs, blocking=blocking)

    @classmethod
    def cancel_all_running(cls, blocking: bool = True) -> None:
        """Terminate all in-flight Codex CLI subprocesses and their child process trees.

        When `blocking=False`, process-tree termination executes concurrently on daemon
        threads so callers on the GUI main thread return immediately.
        """
        cls._cancel_event.set()
        with cls._proc_lock:
            procs = list(cls._active_procs)
            cls._active_procs.clear()
            cls._procs_by_cancel_id.clear()
        cls._terminate_procs(procs, blocking=blocking)

    def _is_cancelled(self, cancel_event: Optional[threading.Event] = None) -> bool:
        return (not self._ignore_global_cancel and self._cancel_event.is_set()) or (
            cancel_event is not None and cancel_event.is_set()
        )

    @staticmethod
    def resolve_codex_binary(configured: str = "codex") -> Optional[str]:
        """Resolve the Codex CLI executable across explicit path, PATH, and Windows npm global dir."""
        cand = (configured or "").strip()
        if cand and os.path.isfile(cand):
            return cand
        if cand:
            found = shutil.which(cand)
            if found:
                return found
        for probe in ("codex", "codex.cmd"):
            found = shutil.which(probe)
            if found:
                return found

        npm_candidates: List[Path] = []
        appdata = (os.environ.get("APPDATA") or "").strip()
        if appdata:
            npm_candidates.append(Path(appdata) / "npm" / "codex.cmd")
            npm_candidates.append(Path(appdata) / "npm" / "codex.exe")
        home_npm = Path.home() / "AppData" / "Roaming" / "npm"
        npm_candidates.append(home_npm / "codex.cmd")
        npm_candidates.append(home_npm / "codex.exe")

        seen: Set[str] = set()
        for path_cand in npm_candidates:
            key = os.path.normcase(str(path_cand))
            if key in seen:
                continue
            seen.add(key)
            if path_cand.is_file():
                return str(path_cand)
        return None

    def is_available(self) -> Tuple[bool, str]:
        exe = self.resolve_codex_binary(self.cfg.codex_cli_path)
        if exe:
            return True, exe
        return (
            False,
            "未在本机找到 `codex` CLI。请先安装 OpenAI Codex CLI（`npm i -g @openai/codex`）并执行 "
            "`codex login` 登录 ChatGPT 订阅账号，或在【设置】中指定 codex 路径。",
        )

    def _model_for_analyze(self) -> str:
        return self.cfg.codex_model.strip()

    def _model_for_script(self) -> str:
        return self.cfg.codex_script_model.strip() or self.cfg.codex_model.strip()

    def _model_for_qa(self) -> str:
        raw = self.cfg.codex_qa_model.strip() or self.cfg.codex_model.strip()
        if is_auto_model(raw):
            return ""
        return raw

    def _build_codex_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        cfg_proxy = _normalize_proxy_url(self.cfg.http_proxy)
        if cfg_proxy:
            for key in _PROXY_ENV_KEYS:
                env[key] = cfg_proxy
        elif not any((env.get(key) or "").strip() for key in _PROXY_ENV_KEYS):
            http_p, https_p = _detect_system_proxies(env)
            if http_p:
                env["HTTP_PROXY"] = http_p
                env["http_proxy"] = http_p
            if https_p:
                env["HTTPS_PROXY"] = https_p
                env["https_proxy"] = https_p

        if any((env.get(key) or "").strip() for key in _PROXY_ENV_KEYS):
            entries: List[str] = []
            seen: Set[str] = set()
            for raw_no_proxy in (env.get("NO_PROXY") or "", env.get("no_proxy") or ""):
                for part in raw_no_proxy.split(","):
                    cleaned = part.strip()
                    if not cleaned:
                        continue
                    folded = cleaned.lower()
                    if folded not in seen:
                        seen.add(folded)
                        entries.append(cleaned)
            for host in _LOOPBACK_NO_PROXY_HOSTS:
                if host not in seen:
                    seen.add(host)
                    entries.append(host)
            merged_no_proxy = ",".join(entries)
            env["NO_PROXY"] = merged_no_proxy
            env["no_proxy"] = merged_no_proxy
        return env

    @staticmethod
    def _stage_image_arg(img_p: str, work_dir: Path, idx: int) -> Optional[str]:
        """Return a safe relative filename inside `work_dir` for `--image`, staging external/unsafe files."""
        if not img_p or not os.path.isfile(img_p):
            return None
        work_resolved = work_dir.resolve()
        img_resolved = Path(img_p).resolve()
        try:
            rel = img_resolved.relative_to(work_resolved)
        except ValueError:
            rel = None
        if rel is not None and len(rel.parts) == 1 and _CODEX_SAFE_REL_NAME_RE.fullmatch(rel.parts[0]):
            return rel.parts[0]
        raw_ext = Path(img_p).suffix.lower()
        safe_ext = raw_ext if _CODEX_SAFE_EXT_RE.fullmatch(raw_ext) else ".png"
        seq = idx
        while True:
            staged_name = f"img_{seq}{safe_ext}"
            staged_path = work_dir / staged_name
            if not staged_path.exists():
                break
            seq += 1
        shutil.copy2(img_p, staged_path)
        return staged_name

    def _run_codex(
        self,
        *,
        prompt: str,
        image_paths: Sequence[str],
        model_name: str,
        work_dir: Path,
        cancel_event: Optional[threading.Event] = None,
        timeout_floor_s: int = 0,
    ) -> dict:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        effective_model = (model_name or "").strip()
        if is_auto_model(effective_model):
            effective_model = ""
        if effective_model and not _CODEX_SAFE_MODEL_RE.fullmatch(effective_model):
            raise ValueError(f"非法的 Codex 模型名称（仅允许字母、数字及 ._:/@-）：{effective_model!r}")
        exe = self.resolve_codex_binary(self.cfg.codex_cli_path)
        if not exe:
            raise RuntimeError(self.is_available()[1])

        out_arg = "codex_output.txt"
        out_file = work_dir / out_arg
        image_args: List[str] = []
        for idx, img_p in enumerate(image_paths):
            safe_img_arg = self._stage_image_arg(img_p, work_dir, idx)
            if safe_img_arg:
                image_args.extend(["--image", safe_img_arg])
        model_args: List[str] = ["-m", effective_model] if effective_model else []

        cmd = [
            exe,
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "-o",
            out_arg,
            *image_args,
            *model_args,
            "--",
            "-",
        ]

        timeout_s = max(
            30.0,
            float(self.cfg.timeout_ms) / 1000.0,
            float(recommended_timeout_s_for_model(effective_model, self.cfg.timeout_ms)) if effective_model else 0.0,
            float(timeout_floor_s or 0),
        )
        codex_env = self._build_codex_env()

        cancelled_after_spawn = False
        with self._proc_lock:
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            proc = subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                env=codex_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if self._is_cancelled(cancel_event):
                cancelled_after_spawn = True
            else:
                self._register_proc_locked(proc, cancel_event)

        if cancelled_after_spawn:
            _kill_process_tree(proc)
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            raise RuntimeError("任务已被用户取消。")

        stop_watch = threading.Event()
        watch_thread: Optional[threading.Thread] = None
        if cancel_event is not None:
            def _watch_cancel() -> None:
                while not stop_watch.wait(0.05):
                    if cancel_event.is_set():
                        _kill_process_tree(proc)
                        return

            watch_thread = threading.Thread(target=_watch_cancel, name="CodexCancelWatch", daemon=True)
            watch_thread.start()

        t0 = time.monotonic()
        try:
            stdout_s, stderr_s = proc.communicate(input=prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            raise RuntimeError(f"Codex CLI 调用超时（>{int(timeout_s)}s）")
        finally:
            stop_watch.set()
            if watch_thread is not None:
                watch_thread.join(timeout=0.5)
            with self._proc_lock:
                self._unregister_proc_locked(proc, cancel_event)

        elapsed_s = time.monotonic() - t0
        model_label = effective_model or "codex_cli"
        call_usage = _parse_codex_ndjson_usage(
            stdout_s,
            elapsed_sec=elapsed_s,
            model_name=model_label,
        )

        if self._is_cancelled(cancel_event):
            self._record_usage(call_usage)
            raise RuntimeError("任务已被用户取消。")

        if proc.returncode != 0:
            self._record_usage(call_usage)
            detail = _extract_codex_error_detail(stdout_s, stderr_s)
            raise RuntimeError(f"Codex CLI 执行失败 (exit {proc.returncode}): {detail}")

        self._record_usage(call_usage)

        out_text = ""
        if out_file.is_file():
            try:
                out_text = out_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                out_text = ""
        if out_text:
            return _extract_json_dict(out_text)
        return _extract_codex_stdout_payload(stdout_s)

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb: Optional[Callable[[str], None]] = None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[BlueprintSpec, int]:
        applied_rot = current_rotation_deg % 360
        precomputed_crop = str((bom_hint or {}).get("part_crop_path") or "")
        raw_model = self._model_for_analyze()
        timeout_floor_s = 0
        if is_auto_model(raw_model):
            decision = route_model_for_analyze(
                "codex_cli",
                self.cfg.timeout_ms,
                image_path=image_path,
                bom_hint=bom_hint,
                vector_summary=str((bom_hint or {}).get("vector_summary") or ""),
                repair_feedback=repair_feedback,
                previous_spec=previous_spec,
            )
            model = decision.model
            timeout_floor_s = decision.timeout_floor_s
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model

        def _once(rot_deg: int, stage: str) -> BlueprintSpec:
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            if progress_cb:
                progress_cb(stage)
            tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_codex_an_"))
            try:
                crop_path = _prepare_part_crop_file(
                    image_path,
                    str(tmp_dir / "part_crop.png"),
                    rot_deg=rot_deg,
                    precomputed_crop_path=precomputed_crop,
                    max_side=2400,
                )
                full_path = str(tmp_dir / "full_sheet.png")
                save_oriented_copy(
                    image_path,
                    full_path,
                    rotation_cw_deg=rot_deg,
                    max_side=1600 if crop_path else 3200,
                )
                imgs = [full_path]
                if crop_path and os.path.isfile(crop_path):
                    imgs.append(crop_path)
                user_prompt = _build_analyze_user_prompt(
                    bom_hint=bom_hint,
                    has_crop=len(imgs) >= 2,
                    repair_feedback=repair_feedback,
                    previous_spec=previous_spec,
                )
                full_prompt = (
                    f"{BLUEPRINT_SYSTEM_PROMPT}\n\n"
                    "【只读执行约束】请直接依据附带图片分析并输出纯 JSON，不要运行任何命令或读写额外文件。\n\n"
                    f"{user_prompt}"
                )
                data = self._run_codex(
                    prompt=full_prompt,
                    image_paths=imgs,
                    model_name=model,
                    work_dir=tmp_dir,
                    cancel_event=cancel_event,
                    timeout_floor_s=timeout_floor_s,
                )
                return BlueprintSpec.model_validate(data)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        first_stage = (
            "Codex根据自检/QA反馈重读修正蓝图尺寸中..."
            if (repair_feedback or "").strip()
            else "Codex读取蓝图尺寸中..."
        )
        spec = _once(applied_rot, first_stage)

        if auto_retry_upright and spec.rotation_needed_deg in (90, 180, 270):
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            rot_delta = spec.rotation_needed_deg
            applied_rot = (applied_rot + rot_delta) % 360
            spec = _once(applied_rot, f"自动扶正{rot_delta}°后二次精读...")
            spec.rotation_needed_deg = 0

        return spec, applied_rot

    def generate_custom_sw_script(
        self,
        spec: BlueprintSpec,
        image_path: str = "",
        rotation_deg: int = 0,
        previous_error: str = "",
        previous_code: str = "",
        source_dxf_path: str = "",
        vector_summary: str = "",
        part_crop_path: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CustomScriptResponse:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        if progress_cb:
            progress_cb("生成异形件SW脚本中..." if not previous_error else "自动修复SW脚本中...")

        raw_model = self._model_for_script()
        timeout_floor_s = 0
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "codex_cli",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_error,
                previous_code=previous_code,
                image_path=image_path or "",
            )
            model = decision.model
            timeout_floor_s = decision.timeout_floor_s
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model
        tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_codex_scr_"))
        try:
            imgs: List[str] = []
            has_full_img = False
            has_crop = False
            crop_path = _prepare_part_crop_file(
                image_path if (image_path and os.path.isfile(image_path)) else None,
                str(tmp_dir / "part_crop.png"),
                rot_deg=rotation_deg,
                precomputed_crop_path=part_crop_path,
                max_side=2400,
            )
            if image_path and os.path.isfile(image_path):
                full_path = str(tmp_dir / "full_sheet.png")
                save_oriented_copy(
                    image_path,
                    full_path,
                    rotation_cw_deg=rotation_deg,
                    max_side=1600 if crop_path else 2400,
                )
                imgs.append(full_path)
                has_full_img = True
            if crop_path and os.path.isfile(crop_path):
                imgs.append(crop_path)
                has_crop = True

            user_prompt = _build_script_user_prompt(
                spec=spec,
                has_full_img=has_full_img,
                has_crop=has_crop,
                previous_error=previous_error,
                previous_code=previous_code,
                source_dxf_path=source_dxf_path,
                vector_summary=vector_summary,
            )
            full_prompt = (
                f"{CUSTOM_SCRIPT_SYSTEM_PROMPT}\n\n"
                "【只读执行约束】请直接输出严格符合 JSON Schema 的纯 JSON，不要运行任何命令或读写额外文件。\n\n"
                f"{user_prompt}"
            )
            data = self._run_codex(
                prompt=full_prompt,
                image_paths=imgs,
                model_name=model,
                work_dir=tmp_dir,
                cancel_event=cancel_event,
                timeout_floor_s=timeout_floor_s,
            )
            return CustomScriptResponse.model_validate(data)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def patch_custom_sw_script(
        self,
        spec: BlueprintSpec,
        base_script: str,
        defect_instructions: str,
        *,
        overview_image_path: str = "",
        crop_image_paths: Sequence[str] = (),
        crop_labels: Sequence[str] = (),
        source_dxf_path: str = "",
        vector_summary: str = "",
        previous_patch_error: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ScriptPatchResponse:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        if progress_cb:
            progress_cb("生成局部增量补丁脚本中...")

        raw_model = self._model_for_script()
        timeout_floor_s = 0
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "codex_cli",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_patch_error or defect_instructions,
                previous_code=base_script,
                image_path=overview_image_path or "",
            )
            model = decision.model
            timeout_floor_s = decision.timeout_floor_s
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            model = raw_model

        tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_codex_patch_"))
        try:
            imgs: List[str] = []
            has_overview = False
            if overview_image_path and os.path.isfile(overview_image_path):
                imgs.append(overview_image_path)
                has_overview = True
            used_labels: List[str] = []
            for idx, cp in enumerate(crop_image_paths):
                if cp and os.path.isfile(cp):
                    imgs.append(cp)
                    used_labels.append(crop_labels[idx] if idx < len(crop_labels) else f"局部图#{idx + 1}")

            user_prompt = build_script_patch_prompt(
                spec=spec,
                base_script=base_script,
                defect_instructions=defect_instructions,
                has_overview=has_overview,
                crop_labels=used_labels,
                source_dxf_path=source_dxf_path,
                vector_summary=vector_summary,
                previous_patch_error=previous_patch_error,
            ) + _schema_instruction(ScriptPatchResponse)
            full_prompt = (
                f"{CUSTOM_SCRIPT_SYSTEM_PROMPT}\n\n"
                "【只读执行约束】请直接输出严格符合 JSON Schema 的纯 JSON，不要运行任何命令或读写额外文件。\n\n"
                f"{user_prompt}"
            )
            data = self._run_codex(
                prompt=full_prompt,
                image_paths=imgs,
                model_name=model,
                work_dir=tmp_dir,
                cancel_event=cancel_event,
                timeout_floor_s=timeout_floor_s,
            )
            return ScriptPatchResponse.model_validate(data)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        generated_3d_png_path: str = "",
        part_crop_path: str = "",
        cancel_event: Optional[threading.Event] = None,
        generated_3d_back_png_path: str = "",
        qa_context: str = "",
    ) -> QAReport:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        has_drw, has_3d = _validate_qa_preview_inputs(
            generated_drw_png_path, generated_3d_png_path, generated_3d_back_png_path
        )
        has_3d_back = _has_distinct_3d_back(
            generated_drw_png_path, generated_3d_png_path, generated_3d_back_png_path, has_drw, has_3d
        )
        model = self._model_for_qa()

        tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_codex_qa_"))
        try:
            imgs: List[str] = []
            multi_ready = False
            try:
                orig_oriented = str(tmp_dir / "qa_orig.png")
                save_oriented_copy(orig_image_path, orig_oriented, rotation_cw_deg=orig_rotation_deg, max_side=2400)
                imgs.append(orig_oriented)
                crop_path = _prepare_part_crop_file(
                    orig_image_path,
                    str(tmp_dir / "part_crop.png"),
                    rot_deg=orig_rotation_deg,
                    precomputed_crop_path=part_crop_path,
                    max_side=2400,
                )
                has_crop = bool(crop_path and os.path.isfile(crop_path))
                if has_crop and crop_path:
                    imgs.append(crop_path)
                if has_drw:
                    qa_drw_path = str(tmp_dir / "qa_drw.png")
                    shutil.copy2(generated_drw_png_path, qa_drw_path)
                    imgs.append(qa_drw_path)
                has_dual_3d = False
                has_sep_back = False
                if has_3d and has_3d_back:
                    dual_path = str(tmp_dir / "qa_dual_3d.png")
                    try:
                        compose_dual_3d_preview(generated_3d_png_path, generated_3d_back_png_path, dual_path)
                        imgs.append(dual_path)
                        has_dual_3d = True
                    except Exception as exc:
                        logger.debug("Codex dual 3D preview compose failed, sending separately: %s", exc)
                        qa_3d_path = str(tmp_dir / "qa_3d.png")
                        shutil.copy2(generated_3d_png_path, qa_3d_path)
                        imgs.append(qa_3d_path)
                        qa_3d_back_path = str(tmp_dir / "qa_3d_back.png")
                        shutil.copy2(generated_3d_back_png_path, qa_3d_back_path)
                        imgs.append(qa_3d_back_path)
                        has_sep_back = True
                elif has_3d:
                    qa_3d_path = str(tmp_dir / "qa_3d.png")
                    shutil.copy2(generated_3d_png_path, qa_3d_path)
                    imgs.append(qa_3d_path)
                elif has_3d_back:
                    qa_3d_back_path = str(tmp_dir / "qa_3d_back.png")
                    shutil.copy2(generated_3d_back_png_path, qa_3d_back_path)
                    imgs.append(qa_3d_back_path)
                    has_sep_back = True
                user_prompt = _build_qa_multi_image_prompt(
                    has_crop=has_crop,
                    has_drw=has_drw,
                    has_3d=has_3d,
                    spec=spec,
                    has_dual_3d=has_dual_3d,
                    has_separate_back_3d=has_sep_back,
                    qa_context=qa_context,
                )
                multi_ready = True
            except Exception as exc:
                logger.debug("Codex QA multi-image prep failed, falling back to composite sheet: %s", exc)
                imgs = []
                multi_ready = False

            if not multi_ready:
                sheet_path = str(tmp_dir / "qa_sheet.png")
                compose_qa_comparison_sheet(
                    orig_image_path=orig_image_path,
                    orig_rotation_deg=orig_rotation_deg,
                    generated_drw_png_path=generated_drw_png_path if has_drw else "",
                    dst_path=sheet_path,
                    part_crop_path=part_crop_path,
                    generated_3d_png_path=generated_3d_png_path if has_3d else "",
                    generated_3d_back_png_path=generated_3d_back_png_path if has_3d_back else "",
                )
                imgs.append(sheet_path)
                user_prompt = _build_qa_composite_prompt(
                    has_drw=has_drw,
                    has_3d=(has_3d or has_3d_back),
                    spec=spec,
                    has_dual_3d=(has_3d and has_3d_back),
                    qa_context=qa_context,
                )

            full_prompt = (
                f"{QA_SYSTEM_PROMPT}\n\n"
                "【只读执行约束】请直接依据附带图片输出严格符合 JSON Schema 的纯 JSON，不要运行任何命令或读写额外文件。\n\n"
                f"{user_prompt}"
            )
            data = self._run_codex(
                prompt=full_prompt,
                image_paths=imgs,
                model_name=model,
                work_dir=tmp_dir,
                cancel_event=cancel_event,
            )
            return QAReport.model_validate(data)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
