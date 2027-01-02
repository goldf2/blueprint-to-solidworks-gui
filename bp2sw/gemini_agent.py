"""Gemini Interactions API agent for blueprint reading, custom SW scripting, and visual QA."""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import List, Optional, Sequence

from google import genai

from .config import AppConfig
from .model_router import (
    is_auto_model,
    resolve_model_for_tier,
    route_model_for_analyze,
    route_model_for_script,
)
from .image_utils import compose_dual_3d_preview, image_to_base64_png, save_part_region_crop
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


BLUEPRINT_SYSTEM_PROMPT = """你是一位精通中国机械制图国家标准（GB/T）和 SolidWorks 建模的高级机械设计工程师。
你的任务是极其严谨、逐像素地读取工业机械零件扫描蓝图，并输出严格符合 JSON Schema 的结构化建模参数。

关键规则（必须严格遵守）：
1. **方向检测**：判断图片当前是否倒置或旋转。横版图纸标题栏（含图号、名称、材料、重量）应在**右下角**。
   - **重要（竖版 A4 防误旋）**：若为竖版 A4 图纸，文字本身已正向可读且底边为通栏标题栏，则图纸**已经正向**，`rotation_needed_deg` 必须填 `0`，切勿为了寻找“右下角标题栏”而误旋转 90°！
   - 若标题栏在左上角（倒置 180°），`rotation_needed_deg` 填 `180`；
   - 若标题栏在左下角（需逆时针90°即顺时针270°），`rotation_needed_deg` 填 `270`；
   - 若标题栏在右上角（需顺时针90°），`rotation_needed_deg` 填 `90`；
   - 若已正向，填 `0`。
2. **折断画法识别**：中国机械图纸常对细长板件/长轴采用双点划线折断画法，**绝对不要把折断线误判为折弯线、筋板或台阶**！务必按标注总长和孔距之和交叉验证（例如 50+250+250+250+250+50=1100）。
3. **粗糙度符号换算（强制 GB/T 规范）**：
   - 旧版 JIS/台湾三角粗糙度符号必须统一换算为国标 GB/T `Ra` 标注写入 `default_roughness` 与 `technical_notes`：
     `▽` -> `Ra12.5`，`▽▽` -> `Ra6.3`，`▽▽▽` -> `Ra1.6`，`▽▽▽▽` -> `Ra0.8`（如 `▽(▽▽▽G)` 写为 `Ra12.5 (磨削Ra1.6)`）。
   - **严禁**在任何字段输出原始 `▽` 或 `△` 字符（SolidWorks 国标仿宋字体缺失该字形会导致工程图导出 PDF 截断）。
4. **V 带轮槽型识别（GB/T 13575.1）**：
   - `Ø120` 等点划线直径为基准直径 `pitch_diameter_mm`，在其上的宽度（如 `14`）为基准宽度 `datum_width_mm`；
   - 外径为 `outer_diameter_mm`，槽底径为 `root_diameter_mm`，槽角如 `34°±30'`，槽距如 `19±0.40`，右侧槽心距右端面为 `right_groove_offset_mm`。
5. **模板类型 `category` 选择**：
   - `plate_with_holes`：平板/挡板/垫板/钻孔钢板（可含通孔、盲孔、长圆槽、四角倒角/圆角）。优先用 `origin_mode="bottom_left"`，将板左下角设为 (0,0)，准确列出每一个孔的 (x_mm, y_mm, diameter_mm)！
   - `shaft_or_bolt`：光轴、阶梯轴、全螺纹螺栓/螺柱、销轴。按从左到右顺序填写每一段 `steps`（长度、外径、是否螺纹、两端倒角）；若含对称扳手扁方请填 `wrench_flats`，端面轴向孔/PCD均布螺孔请填 `end_bolt_holes`，径向通孔/盲孔/油孔请填 `radial_holes`——具备这些特征的轴优先使用 `shaft_or_bolt`，不要不必要地回退到 `custom_script`！
   - `v_pulley`：单槽或多槽 V 型皮带轮（含轮毂、内孔、键槽）。
   - `bushing_or_flange`：圆垫片、轴套、定位套、带螺孔法兰盘（支持 `chamfer_mm` 端面倒角、`bore_fillet_mm` 内孔圆角、`step_fillet_mm` 台阶根部圆角）。
   - `profile_tube`：方钢管、矩形钢管、圆管、槽钢定尺切割件（如 50×50×6 方管）。
   - `custom_script`：无法归入以上 5 类的异形机加件、带多方向特征的轴承座/支架/齿轮/焊接件。若选此项，必须在 `custom_geometry_summary` 中详尽列出每个视图的所有关键坐标、孔位、槽位和特征步骤。
   - `non_part_drawing`：多零件装配图、布置图、电气原理图、气动/液压回路图、示意图等非单一加工零件图（无单件制造尺寸）。若选此项，请在 `non_part_reason` 中简明说明图纸类型与跳过原因，勿强行套用零件建模模板。
6. **只填图纸上真实可见或可严格推算出的尺寸**，看不清的尺寸必须在 `warnings` 中明确指出，绝不编造。
7. **繁体中文转写**：若原图零件名称、材料或技术要求使用繁体中文，请统一转写为简体中文输出。
8. **完整 2D 工程图标注清单与视图规划（重要）**：
   - 请务必输出 `drawing_annotations` 数组，完整列出原蓝图上的每一项关键标注（外形尺寸、孔径/孔数、螺纹、PCD 分度圆、倒角、圆角、槽宽/槽深、台阶长度、公差、粗糙度），力求与原蓝图标注总数一致，切勿遗漏；
   - 每条标注含 `label`、`view`（`front`/`top`/`right`/`left`/`end`/`section_aa`）、`dim_type`（`linear`/`diameter`/`radius`/`thread`/`chamfer`/`angle`/`roughness`/`note`），以及可选的 `value_mm`、`tolerance`、`count_prefix`、`anchor_mm`、`notes`；
   - 请同步输出 `drawing_views`（`need_top_view`、`need_side_view`、`need_section_aa`、`section_axis`、`section_offset_mm`），按零件内部孔槽与结构复杂度推荐最清晰的国标视图组合。
   - 可选输出 `machining_features` 对象（如 `blank_type`、`gear_teeth`、`gear_module`、`hole_count`、`tapped_count`、`keyway`、`oil_groove`），在同一次识图中记录典型机加工特征（无则返回空或省略）。
"""

CUSTOM_SCRIPT_SYSTEM_PROMPT = """你是 SolidWorks 2016–2026 Python COM（pywin32）建模专家。
请根据给定的零件结构化规格，编写一段干净、可靠、可直接执行的 Python 代码，在已新建的空白中文 SolidWorks 零件文档 `doc` 中构建准确的 3D 实体。

运行上下文已提供以下变量和辅助函数（不要重新 import 或新建/保存/关闭 doc）：
- `sw`: SolidWorks Application 对象
- `doc`: 当前空白零件 IModelDoc2（已设置 `sm.AddToDB = True` 禁用草图自动捕捉！）
- `sm`: `doc.SketchManager`
- `fm`: `doc.FeatureManager`
- `empty`: `VARIANT(VT_DISPATCH, None)`（已提供 `VARIANT`、`make_variant(vt, val)` 及 `VT_ARRAY`/`VT_DISPATCH`/`VT_R8`/`VT_I4`/`VT_BSTR`/`VT_BYREF` 常量，禁止引用 `win32com`/`pythoncom`）
- `math`: Python 标准库 `math`
- `unwrap(v)`: 安全读取 SW 2016–2026 COM 属性/0参方法（例如 `unwrap(doc.EditRebuild3)`）
- `select_plane(doc, ["前视基准面", "Front Plane"])`: 选中基准面（支持 `前视基准面`/`上视基准面`/`右视基准面`）
- `find_last_sketch(doc)`: 获取特征树中最后一个草图名称
- `extrude_boss(doc, sk_name, depth_mm, mid_plane=False)`: 拉伸凸台（单位 mm；`mid_plane=False` 沿草图法向 `+Normal` 拉伸）
- `extrude_cut_through_all(doc, sk_name)`: 双向完全贯穿拉伸切除
- `extrude_cut_blind(doc, sk_name, depth_mm, flip_dir=False, allow_auto_flip=True)`: 给定深度拉伸切除（单位 mm；SolidWorks 盲孔切除默认沿 `-Normal`，未切入实体时 `allow_auto_flip=True` 会自动翻转方向重试）
- `revolve_boss(doc, sk_name, angle_deg=360.0)`: 绕草图中心线旋转凸台

CRITICAL SolidWorks 2016–2026 COM 规则：
0. 跨版本兼容：避免使用仅 SW 2020+/2021+ 可用的 API（如 `CreateMassProperty2`、`SaveAs3`、`SetDisplayMode4`、`FeatureCut4`、`HoleWizard6`），优先使用已提供的辅助函数或 SW 2016+ 通用 API（如 `FeatureExtrusion2`、`FeatureCut3`、`FeatureRevolve2`、`InsertRefPlane`）。
1. 所有草图绘制坐标单位均为 **米（mm / 1000.0）**！
2. 严禁直接调用无参 COM 属性加括号（如 `doc.EditRebuild3()` 会报 `'bool' object is not callable`），必须用 `unwrap(doc.EditRebuild3)`！
3. 草图绘制完必须调用 `sm.InsertSketch(True)` 退出草图，再调用 `extrude_boss` / `revolve_boss` / `extrude_cut_through_all`。
4. **拉伸与切除方向陷阱**：`extrude_boss(..., mid_plane=False)` 沿草图法向 `+Normal` 拉伸，而 SolidWorks 盲孔切除（`FeatureCut3`）默认沿 `-Normal`（反方向）切除！对于通孔、通窗、贯穿开口请**优先使用 `extrude_cut_through_all`**；仅对盲孔/盲槽使用 `extrude_cut_blind`（已内置 `allow_auto_flip=True` 在未切入时自动翻转重试）。
5. **基准面坐标系与禁止 SelectByRay**：严禁调用 `SelectByRay` 选任意实体面直接草绘孔或凸台（反向实体面局部坐标轴与标准基准面相反，极易把孔画到实体外空气中导致悬空）；统一在三大标准基准面或用 `fm.InsertRefPlane(8 / 264, dist_m, 0, 0, 0, 0)` 偏置标准基准面上草绘。三大标准基准面草图局部 `(u, v)` 与模型 `(X, Y, Z)` 精确对照：
   - `前视基准面` (XY): `u = +X, v = +Y, +Normal = +Z`
   - `上视基准面` (XZ): `u = +X, v = -Z, +Normal = +Y`（注意局部 `v` 轴指向模型 `-Z`！）
   - `右视基准面` (YZ): `u = -Z, v = +Y, +Normal = +X`（注意局部 `u` 轴指向模型 `-Z`！）
6. **钣金/薄板接缝防零厚度**：相邻折板/补强板与主壳交接处请重叠 `0.1~0.5mm` 或保证实体面重合，避免仅边线接触触发零厚度拉伸失败。
7. 旋转特征必须在草图内用 `sm.CreateCenterLine(...)` 画一条中心线作为旋转轴，且轮廓严格位于中心线一侧不自交。
8. 请同步在返回 JSON 中填写 `drawing_annotations`（完整覆盖原蓝图每一项尺寸、孔径、螺纹、倒角、圆角、PCD、公差，匹配原图标注总数）与 `drawing_views`（推荐是否需要俯视图、侧视图、A-A 剖视图及剖切方向/偏移）。
9. 只输出纯 Python 代码到 `python_code` 字段，不要包含 markdown 代码块标记。
"""

QA_SYSTEM_PROMPT = """你是机械工程图与 3D CAD 质量审核专家。
你将同时看到原始扫描蓝图（及可选的去图框放大零件主体图）与由 SolidWorks 自动生成的新国标 2D 工程图和/或 3D 实体等轴测预览图。

请逐项核对并给出客观的中文质量评审报告：
1. 3D 主体几何造型与 2D 投影视图（孔数/孔位、键槽、带槽数、阶梯、倒角/圆角、穿透方向）是否与原图一致；
   - **双角度 3D 必查**：若附带了双角度 3D 预览（正面主视角与背面视角），请务必**同时检查正面与背面两个 3D 视角**后再判定任何孔、止口、台阶或凹槽是否缺失，切勿因单视角遮挡而误判漏特征！
   - 请对照高清原图逐项核对数值，避免因缩放失真误读原始蓝图数字。
2. 关键尺寸、公差（如 H7、js9、±0.40）、螺纹规格、板厚是否准确且无遗漏；
3. 视图排布、标注文字与视图标题之间是否存在明显遮挡/重叠；
4. 标题栏（图号、名称、材料、重量、比例）和技术要求是否完整。

分项评分与标注计数要求（务必同步填写）：
- `geometry_3d_score` (0-100)：仅评判 3D 实体几何造型还原度（形状、孔槽、台阶、比例是否与原蓝图一致），不受 2D 漏标干扰；
- `drawing_2d_score` (0-100)：仅评判 2D 国标工程图的视图完整性、尺寸标注覆盖度、公差/粗糙度、排版遮挡与标题栏；
- `orig_dim_count`：估算原始蓝图上可见的标注总数（含尺寸、孔标、粗糙度、倒角）；
- `gen_dim_count`：清点 SW 生成 2D 工程图上实际已标出的标注总数（重点核对是否存在大量漏标）；
- `issues[].category`：每条缺陷必须归类为 `"geometry_3d"`（3D 几何缺陷）、`"drawing_2d"`（2D 工程图/标注缺陷）或 `"title_block"`（标题栏/技术要求缺陷）。

若存在致命几何错误（如漏孔、尺寸数量级错误、槽数不对、3D 实体造型明显不符），`passed` 必须为 `false`，并在 `issues` 中给出明确、可执行的修复建议。
""" + QA_CAD_SIMPLIFICATION_RULE + "\n"


def _pick_usage_int(obj: object, *keys: str) -> int:
    for key in keys:
        raw = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
        coerced = coerce_non_neg_int(raw)
        if coerced > 0:
            return coerced
    return 0


def _extract_usage_from_interaction(
    interaction: object,
    *,
    elapsed_sec: float,
    model_name: str,
) -> TokenUsageStats:
    safe_elapsed = round(coerce_non_neg_float(elapsed_sec), 3)
    usage_obj = getattr(interaction, "usage", None)
    if usage_obj is None:
        usage_obj = getattr(interaction, "usage_metadata", None)
    if usage_obj is None:
        return TokenUsageStats(
            call_count=1,
            duration_sec=safe_elapsed,
            model_used=model_name,
        )
    return TokenUsageStats(
        input_tokens=_pick_usage_int(usage_obj, "total_input_tokens", "input_tokens", "prompt_token_count"),
        output_tokens=_pick_usage_int(
            usage_obj,
            "total_output_tokens",
            "output_tokens",
            "candidates_token_count",
            "response_token_count",
        ),
        thinking_tokens=_pick_usage_int(usage_obj, "total_thought_tokens", "thinking_tokens", "thoughts_token_count"),
        cache_read_tokens=_pick_usage_int(
            usage_obj,
            "total_cached_tokens",
            "cache_read_tokens",
            "cached_content_token_count",
        ),
        total_tokens=_pick_usage_int(usage_obj, "total_tokens", "total_token_count"),
        call_count=1,
        duration_sec=safe_elapsed,
        model_used=model_name,
    )


class GeminiBlueprintAgent:
    """Wrapper around the current official google-genai Interactions API."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self._usage_lock = threading.Lock()
        self._accumulated_usage = TokenUsageStats()

    @property
    def last_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            return self._accumulated_usage.model_copy()

    def consume_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            snap = self._accumulated_usage.model_copy()
            self._accumulated_usage = TokenUsageStats()
            return snap

    def _record_interaction_usage(self, interaction: object, elapsed_sec: float, model_name: str) -> None:
        call_usage = _extract_usage_from_interaction(
            interaction,
            elapsed_sec=elapsed_sec,
            model_name=model_name,
        )
        with self._usage_lock:
            self._accumulated_usage = self._accumulated_usage.merged(call_usage)

    def _build_client(self) -> genai.Client:
        api_key = self.cfg.resolve_api_key()
        if not api_key:
            raise ValueError("未配置 Gemini API Key，请先点击顶部【设置】填写 API Key 或配置环境变量 GEMINI_API_KEY。")

        http_options: dict = {"timeout": max(30000, int(self.cfg.timeout_ms))}
        proxy = self.cfg.http_proxy.strip()
        if proxy:
            http_options["client_args"] = {"proxy": proxy}
        if self.cfg.gemini_base_url.strip():
            http_options["base_url"] = self.cfg.gemini_base_url.strip()

        return genai.Client(api_key=api_key, http_options=http_options)

    @staticmethod
    def _prepare_part_crop_b64(
        image_path: str,
        rot_deg: int,
        precomputed_crop_path: str = "",
        max_side: int = 2400,
    ) -> Optional[tuple[str, str]]:
        """Encode either a pre-rendered DWG part crop or an auto-detected raster part crop to base64 PNG."""
        if precomputed_crop_path and os.path.isfile(precomputed_crop_path):
            try:
                return image_to_base64_png(precomputed_crop_path, rotation_cw_deg=rot_deg, max_side=max_side)
            except Exception as exc:
                logger.debug("Precomputed part crop load skipped (%s): %s", precomputed_crop_path, exc)
        tmp_dir = tempfile.mkdtemp(prefix="bp2sw_gemcrop_")
        tmp_crop = str(Path(tmp_dir) / "part_crop.png")
        try:
            saved = save_part_region_crop(image_path, tmp_crop, rotation_cw_deg=rot_deg, max_side=max_side)
            if saved and os.path.isfile(saved):
                return image_to_base64_png(saved, rotation_cw_deg=0, max_side=max_side)
        except Exception as exc:
            logger.debug("Auto part-region crop skipped (%s): %s", image_path, exc)
        finally:
            try:
                if os.path.isfile(tmp_crop):
                    os.remove(tmp_crop)
            except OSError:
                pass
            try:
                os.rmdir(tmp_dir)
            except OSError:
                pass
        return None

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb=None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
    ) -> tuple[BlueprintSpec, int]:
        """
        Analyze a blueprint image via Gemini Interactions API.
        Returns (BlueprintSpec, final_applied_rotation_cw_deg).
        """
        client = self._build_client()
        applied_rot = current_rotation_deg % 360
        precomputed_crop = str((bom_hint or {}).get("part_crop_path") or "")
        cleaned_feedback = (repair_feedback or "").strip()

        raw_model = self.cfg.gemini_model
        if is_auto_model(raw_model):
            decision = route_model_for_analyze(
                "gemini_api",
                self.cfg.timeout_ms,
                image_path=image_path,
                bom_hint=bom_hint,
                vector_summary=str((bom_hint or {}).get("vector_summary") or ""),
                repair_feedback=cleaned_feedback,
                previous_spec=previous_spec,
            )
            effective_model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            effective_model = raw_model

        def _call_once(rot_deg: int, stage: str) -> BlueprintSpec:
            if progress_cb:
                progress_cb(stage)
            b64, mime = image_to_base64_png(image_path, rotation_cw_deg=rot_deg)
            crop_pair = self._prepare_part_crop_b64(
                image_path,
                rot_deg=rot_deg,
                precomputed_crop_path=precomputed_crop,
                max_side=2400,
            )
            hint_lines = []
            if bom_hint:
                hint_lines.append(
                    f"BOM/CAD 参考信息（以图纸实标为准）：图号={bom_hint.get('drawing_number','')}, "
                    f"名称={bom_hint.get('part_name','')}, 材料={bom_hint.get('material','')}, "
                    f"件数={bom_hint.get('qty','')}, 净重={bom_hint.get('weight_kg','')}kg。"
                )
                if bom_hint.get("vector_summary"):
                    hint_lines.append(f"CAD 矢量解析摘要：{bom_hint['vector_summary']}")
            if crop_pair is not None:
                hint_lines.append(
                    "附图1为完整原图（用于读取标题栏、通用公差、工艺/技术要求及方向）；"
                    "附图2为自动去除图框与标题栏后的高清放大零件主体视图（用于精准核对每个尺寸、公差、孔位与沟槽细节）。"
                )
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
            prompt = (
                "请完整、严谨地识别这张机械蓝图，提取标题栏信息和全部精确几何尺寸、公差、粗糙度与技术要求，"
                "按 JSON Schema 输出结构化建模规格。\n" + "\n".join(hint_lines)
            )
            inputs = [
                {"type": "text", "text": prompt},
                {
                    "type": "image",
                    "data": b64,
                    "mime_type": mime,
                    "resolution": self.cfg.media_resolution,
                },
            ]
            if crop_pair is not None:
                crop_b64, crop_mime = crop_pair
                inputs.append(
                    {
                        "type": "image",
                        "data": crop_b64,
                        "mime_type": crop_mime,
                        "resolution": self.cfg.media_resolution,
                    }
                )
            t0 = time.monotonic()
            interaction = client.interactions.create(
                model=effective_model,
                system_instruction=BLUEPRINT_SYSTEM_PROMPT,
                input=inputs,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": BlueprintSpec.model_json_schema(),
                },
                generation_config={
                    "thinking_level": self.cfg.thinking_level,
                },
            )
            self._record_interaction_usage(interaction, time.monotonic() - t0, effective_model)
            return BlueprintSpec.model_validate_json(interaction.output_text)

        first_stage = "Gemini根据自检/QA反馈重读修正蓝图尺寸中..." if cleaned_feedback else "Gemini读取蓝图尺寸中..."
        spec = _call_once(applied_rot, first_stage)

        # If scan was rotated and user wants automatic upright re-read for maximum precision
        if auto_retry_upright and spec.rotation_needed_deg in (90, 180, 270):
            rot_delta = spec.rotation_needed_deg
            applied_rot = (applied_rot + rot_delta) % 360
            spec = _call_once(applied_rot, f"自动扶正{rot_delta}°后二次精读...")
            spec.rotation_needed_deg = 0

        return spec, applied_rot

    def generate_custom_sw_script(
        self,
        spec: BlueprintSpec,
        image_path: Optional[str] = None,
        rotation_deg: int = 0,
        previous_error: str = "",
        previous_code: str = "",
        source_dxf_path: str = "",
        vector_summary: str = "",
        part_crop_path: str = "",
        progress_cb=None,
    ) -> CustomScriptResponse:
        """Generate (or self-repair) a SolidWorks Python build script for custom/complex geometry."""
        if progress_cb:
            progress_cb("生成异形件SW脚本中..." if not previous_error else "自动修复SW脚本中...")
        client = self._build_client()
        text_parts = [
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
                    f"\n上一次脚本执行失败，请修复报错并重新输出完整可执行的 python_code。\n"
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
                "并同步输出完整的 `drawing_annotations`（覆盖原蓝图全部尺寸/孔标/螺纹/倒角/圆角/PCD/公差）"
                "与 `drawing_views`（视图与剖视规划）。"
            )

        crop_pair = None
        if image_path and os.path.exists(image_path):
            crop_pair = self._prepare_part_crop_b64(
                image_path,
                rot_deg=rotation_deg,
                precomputed_crop_path=part_crop_path,
                max_side=2000,
            )
            if crop_pair is not None:
                text_parts.append("\n附图1为完整图纸，附图2为放大后的去图框零件主体视图，请对照核准几何细节。")
        elif part_crop_path and os.path.isfile(part_crop_path):
            try:
                crop_pair = image_to_base64_png(part_crop_path, rotation_cw_deg=rotation_deg, max_side=2000)
            except Exception:
                crop_pair = None

        inputs = [{"type": "text", "text": "\n".join(text_parts)}]
        if image_path and os.path.exists(image_path):
            b64, mime = image_to_base64_png(image_path, rotation_cw_deg=rotation_deg, max_side=2000)
            inputs.append(
                {
                    "type": "image",
                    "data": b64,
                    "mime_type": mime,
                    "resolution": self.cfg.media_resolution,
                }
            )
        if crop_pair is not None:
            crop_b64, crop_mime = crop_pair
            inputs.append(
                {
                    "type": "image",
                    "data": crop_b64,
                    "mime_type": crop_mime,
                    "resolution": self.cfg.media_resolution,
                }
            )

        raw_model = self.cfg.gemini_model
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "gemini_api",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_error,
                previous_code=previous_code,
                image_path=image_path or "",
            )
            effective_model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            effective_model = raw_model

        t0 = time.monotonic()
        interaction = client.interactions.create(
            model=effective_model,
            system_instruction=CUSTOM_SCRIPT_SYSTEM_PROMPT,
            input=inputs,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": CustomScriptResponse.model_json_schema(),
            },
            generation_config={"thinking_level": self.cfg.thinking_level},
        )
        self._record_interaction_usage(interaction, time.monotonic() - t0, effective_model)
        return CustomScriptResponse.model_validate_json(interaction.output_text)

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
        progress_cb=None,
    ) -> ScriptPatchResponse:
        """Generate a minimal incremental SolidWorks script patch using overview + defect crop images."""
        if progress_cb:
            progress_cb("生成局部增量补丁脚本中...")
        client = self._build_client()

        has_overview = False
        used_labels: List[str] = []
        img_blocks = []
        if overview_image_path and os.path.isfile(overview_image_path):
            ov_b64, ov_mime = image_to_base64_png(overview_image_path, rotation_cw_deg=0, max_side=1600)
            img_blocks.append(
                {
                    "type": "image",
                    "data": ov_b64,
                    "mime_type": ov_mime,
                    "resolution": self.cfg.media_resolution,
                }
            )
            has_overview = True
        for idx, cp in enumerate(crop_image_paths):
            if cp and os.path.isfile(cp):
                c_b64, c_mime = image_to_base64_png(cp, rotation_cw_deg=0, max_side=1200)
                img_blocks.append(
                    {
                        "type": "image",
                        "data": c_b64,
                        "mime_type": c_mime,
                        "resolution": "high",
                    }
                )
                used_labels.append(crop_labels[idx] if idx < len(crop_labels) else f"局部图#{idx + 1}")

        prompt_text = build_script_patch_prompt(
            spec=spec,
            base_script=base_script,
            defect_instructions=defect_instructions,
            has_overview=has_overview,
            crop_labels=used_labels,
            source_dxf_path=source_dxf_path,
            vector_summary=vector_summary,
            previous_patch_error=previous_patch_error,
        )

        raw_model = self.cfg.gemini_model
        if is_auto_model(raw_model):
            decision = route_model_for_script(
                "gemini_api",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_patch_error or defect_instructions,
                previous_code=base_script,
                image_path=overview_image_path or "",
            )
            effective_model = decision.model
            if progress_cb:
                progress_cb(decision.summary_line())
        else:
            effective_model = raw_model

        t0 = time.monotonic()
        interaction = client.interactions.create(
            model=effective_model,
            system_instruction=CUSTOM_SCRIPT_SYSTEM_PROMPT,
            input=[{"type": "text", "text": prompt_text}, *img_blocks],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": ScriptPatchResponse.model_json_schema(),
            },
            generation_config={"thinking_level": self.cfg.thinking_level},
        )
        self._record_interaction_usage(interaction, time.monotonic() - t0, effective_model)
        return ScriptPatchResponse.model_validate_json(interaction.output_text)

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb=None,
        generated_3d_png_path: str = "",
        part_crop_path: str = "",
        generated_3d_back_png_path: str = "",
        qa_context: str = "",
    ) -> QAReport:
        """Visually compare the original scanned blueprint against the generated SolidWorks drawing and/or 3D preview."""
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        has_drw = bool(generated_drw_png_path and os.path.isfile(generated_drw_png_path))
        has_3d = bool(generated_3d_png_path and os.path.isfile(generated_3d_png_path))
        norm_drw = os.path.normcase(os.path.abspath(generated_drw_png_path)) if has_drw else ""
        if has_drw and has_3d and os.path.normcase(os.path.abspath(generated_3d_png_path)) == norm_drw:
            has_3d = False
        has_3d_back = bool(generated_3d_back_png_path and os.path.isfile(generated_3d_back_png_path))
        if has_3d_back:
            norm_back = os.path.normcase(os.path.abspath(generated_3d_back_png_path))
            if (has_drw and norm_back == norm_drw) or (
                has_3d and norm_back == os.path.normcase(os.path.abspath(generated_3d_png_path))
            ):
                has_3d_back = False
        if not has_drw and not has_3d and not has_3d_back:
            raise FileNotFoundError("视觉 QA 缺少可用的 SolidWorks 生成预览图（工程图与 3D 预览均不存在）。")

        client = self._build_client()
        orig_b64, orig_mime = image_to_base64_png(orig_image_path, rotation_cw_deg=orig_rotation_deg, max_side=2000)
        crop_pair = self._prepare_part_crop_b64(
            orig_image_path,
            rot_deg=orig_rotation_deg,
            precomputed_crop_path=part_crop_path,
            max_side=2000,
        )

        img_descs = ["图片1：原始完整机械蓝图（参考标准）"]
        img_blocks = [
            {"type": "image", "data": orig_b64, "mime_type": orig_mime, "resolution": "high"},
        ]
        idx = 2
        if crop_pair is not None:
            crop_b64, crop_mime = crop_pair
            img_descs.append(f"图片{idx}：原始去图框放大零件主体图（高清几何与尺寸细节）")
            img_blocks.append({"type": "image", "data": crop_b64, "mime_type": crop_mime, "resolution": "high"})
            idx += 1
        if has_drw:
            gen_b64, gen_mime = image_to_base64_png(generated_drw_png_path, rotation_cw_deg=0, max_side=2000)
            img_descs.append(f"图片{idx}：SolidWorks 生成的新国标 2D 工程图")
            img_blocks.append({"type": "image", "data": gen_b64, "mime_type": gen_mime, "resolution": "high"})
            idx += 1

        tmp_dual_dir: Optional[str] = None
        try:
            if has_3d and has_3d_back:
                tmp_dual_dir = tempfile.mkdtemp(prefix="bp2sw_gemdual_")
                dual_path = str(Path(tmp_dual_dir) / "dual_3d.png")
                try:
                    compose_dual_3d_preview(generated_3d_png_path, generated_3d_back_png_path, dual_path)
                    d_b64, d_mime = image_to_base64_png(dual_path, rotation_cw_deg=0, max_side=2400)
                    img_descs.append(
                        f"图片{idx}：SolidWorks 双角度 3D 实体预览图（左：主视角 | 右：背面视角，请同时检查正反两面特征）"
                    )
                    img_blocks.append({"type": "image", "data": d_b64, "mime_type": d_mime, "resolution": "high"})
                    idx += 1
                except Exception as exc:
                    logger.debug("compose_dual_3d_preview failed in Gemini agent, sending separate 3D views: %s", exc)
                    p3d_b64, p3d_mime = image_to_base64_png(generated_3d_png_path, rotation_cw_deg=0, max_side=2000)
                    img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体主视角预览图")
                    img_blocks.append({"type": "image", "data": p3d_b64, "mime_type": p3d_mime, "resolution": "high"})
                    idx += 1
                    b3d_b64, b3d_mime = image_to_base64_png(generated_3d_back_png_path, rotation_cw_deg=0, max_side=2000)
                    img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体背面视角预览图")
                    img_blocks.append({"type": "image", "data": b3d_b64, "mime_type": b3d_mime, "resolution": "high"})
                    idx += 1
            elif has_3d:
                p3d_b64, p3d_mime = image_to_base64_png(generated_3d_png_path, rotation_cw_deg=0, max_side=2000)
                img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体等轴测预览图")
                img_blocks.append({"type": "image", "data": p3d_b64, "mime_type": p3d_mime, "resolution": "high"})
                idx += 1
            elif has_3d_back:
                b3d_b64, b3d_mime = image_to_base64_png(generated_3d_back_png_path, rotation_cw_deg=0, max_side=2000)
                img_descs.append(f"图片{idx}：SolidWorks 生成的 3D 实体背面等轴测预览图")
                img_blocks.append({"type": "image", "data": b3d_b64, "mime_type": b3d_mime, "resolution": "high"})
                idx += 1
        finally:
            if tmp_dual_dir:
                try:
                    for child in Path(tmp_dual_dir).iterdir():
                        child.unlink(missing_ok=True)
                    Path(tmp_dual_dir).rmdir()
                except OSError:
                    pass

        ctx = ""
        if spec:
            ctx = f"\n参考规格：图号 {spec.drawing_number}，名称 {spec.part_name}，材料 {spec.material}，重量 {spec.blueprint_weight_kg}kg。"

        qa_ctx_block = f"\n{qa_context.strip()}" if (qa_context or "").strip() else ""
        prompt_text = (
            "请对比以下高分辨率独立图片，同时审查 3D 实体几何造型与 2D 国标工程图精度：\n"
            + "\n".join(f"- {d}" for d in img_descs)
            + ctx
            + "\n审查要求：务必同时核对正反两个 3D 视角（如提供）后再判定任何孔、止口、台阶或凹槽是否缺失；"
            "请直接在高清原图上确认尺寸数字，避免因缩放误读。"
            "\n请分别填写 `geometry_3d_score`（仅评 3D 几何）、`drawing_2d_score`（仅评 2D 视图/标注/公差/标题栏）、"
            "`orig_dim_count`（原蓝图标注总数估算）、`gen_dim_count`（生成工程图已标出总数），"
            "并为每条 `issues` 注明 `category`（`geometry_3d` / `drawing_2d` / `title_block`）。"
            "\n对于每条 `critical` 或 `warning` 缺陷，请同时填写："
            "`defect_type`（`missing_feature` / `wrong_dimension` / `missing_annotation` / `layout_overlap`）、"
            "`bbox_orig`（严格基于【图片1：扶正后完整原始蓝图】的 `[y1, x1, y2, x2]` 0-1000 归一化坐标，切勿使用裁剪放大图坐标），"
            "以及 `bbox_gen`（SW 生成工程图中可见时的 `[y1, x1, y2, x2]` 0-1000 归一化坐标）。"
            + qa_ctx_block
        )

        qa_model = (self.cfg.qa_model or self.cfg.gemini_model).strip()
        if is_auto_model(qa_model):
            qa_model = resolve_model_for_tier("gemini_api", "fast")
        t0 = time.monotonic()
        interaction = client.interactions.create(
            model=qa_model,
            system_instruction=QA_SYSTEM_PROMPT,
            input=[{"type": "text", "text": prompt_text}, *img_blocks],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": QAReport.model_json_schema(),
            },
            generation_config={"thinking_level": "medium"},
        )
        self._record_interaction_usage(interaction, time.monotonic() - t0, qa_model)
        return QAReport.model_validate_json(interaction.output_text)
