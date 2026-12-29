"""Gemini Interactions API agent for blueprint reading, custom SW scripting, and visual QA."""

from __future__ import annotations

import os
from typing import Optional

from google import genai

from .config import AppConfig
from .image_utils import image_to_base64_png
from .schemas import BlueprintSpec, CustomScriptResponse, QAReport


BLUEPRINT_SYSTEM_PROMPT = """你是一位精通中国机械制图国家标准（GB/T）和 SolidWorks 建模的高级机械设计工程师。
你的任务是极其严谨、逐像素地读取工业机械零件扫描蓝图，并输出严格符合 JSON Schema 的结构化建模参数。

关键规则（必须严格遵守）：
1. **方向检测**：判断图片当前是否倒置或旋转。标题栏（含图号、名称、材料、重量）应在**右下角**。
   - 若标题栏在左上角（倒置 180°），`rotation_needed_deg` 填 `180`；
   - 若标题栏在左下角（需逆时针90°即顺时针270°），`rotation_needed_deg` 填 `270`；
   - 若标题栏在右上角（需顺时针90°），`rotation_needed_deg` 填 `90`；
   - 若已正向，填 `0`。
2. **折断画法识别**：中国机械图纸常对细长板件/长轴采用双点划线折断画法，**绝对不要把折断线误判为折弯线、筋板或台阶**！务必按标注总长和孔距之和交叉验证（例如 50+250+250+250+250+50=1100）。
3. **V 带轮槽型识别（GB/T 13575.1）**：
   - `Ø120` 等点划线直径为基准直径 `pitch_diameter_mm`，在其上的宽度（如 `14`）为基准宽度 `datum_width_mm`；
   - 外径为 `outer_diameter_mm`，槽底径为 `root_diameter_mm`，槽角如 `34°±30'`，槽距如 `19±0.40`，右侧槽心距右端面为 `right_groove_offset_mm`。
4. **模板类型 `category` 选择**：
   - `plate_with_holes`：平板/挡板/垫板/钻孔钢板（可含通孔、盲孔、长圆槽、四角倒角/圆角）。优先用 `origin_mode="bottom_left"`，将板左下角设为 (0,0)，准确列出每一个孔的 (x_mm, y_mm, diameter_mm)！
   - `shaft_or_bolt`：光轴、阶梯轴、全螺纹螺栓/螺柱、销轴。按从左到右顺序填写每一段 `steps`（长度、外径、是否螺纹、两端倒角）。
   - `v_pulley`：单槽或多槽 V 型皮带轮（含轮毂、内孔、键槽）。
   - `bushing_or_flange`：圆垫片、轴套、定位套、带螺孔法兰盘。
   - `profile_tube`：方钢管、矩形钢管、圆管、槽钢定尺切割件（如 50×50×6 方管）。
   - `custom_script`：无法归入以上 5 类的异形机加件、带多方向特征的轴承座/支架/齿轮/焊接件。若选此项，必须在 `custom_geometry_summary` 中详尽列出每个视图的所有关键坐标、孔位、槽位和特征步骤。
5. **只填图纸上真实可见或可严格推算出的尺寸**，看不清的尺寸必须在 `warnings` 中明确指出，绝不编造。
"""

CUSTOM_SCRIPT_SYSTEM_PROMPT = """你是 SolidWorks 2025/2026 Python COM（pywin32）建模专家。
请根据给定的零件结构化规格，编写一段干净、可靠、可直接执行的 Python 代码，在已新建的空白中文 SolidWorks 零件文档 `doc` 中构建准确的 3D 实体。

运行上下文已提供以下变量和辅助函数（不要重新 import 或新建/保存/关闭 doc）：
- `sw`: SolidWorks Application 对象
- `doc`: 当前空白零件 IModelDoc2（已设置 `sm.AddToDB = True` 禁用草图自动捕捉！）
- `sm`: `doc.SketchManager`
- `fm`: `doc.FeatureManager`
- `empty`: `VARIANT(VT_DISPATCH, None)`（已提供 `VARIANT`、`make_variant(vt, val)` 及 `VT_ARRAY`/`VT_DISPATCH`/`VT_R8`/`VT_I4`/`VT_BSTR`/`VT_BYREF` 常量，禁止引用 `win32com`/`pythoncom`）
- `math`: Python 标准库 `math`
- `unwrap(v)`: 安全读取 SW 2025/2026 COM 属性/0参方法（例如 `unwrap(doc.EditRebuild3)`）
- `select_plane(doc, ["前视基准面", "Front Plane"])`: 选中基准面（支持 `前视基准面`/`上视基准面`/`右视基准面`）
- `find_last_sketch(doc)`: 获取特征树中最后一个草图名称
- `extrude_boss(doc, sk_name, depth_mm, mid_plane=False)`: 拉伸凸台（单位 mm）
- `extrude_cut_through_all(doc, sk_name)`: 双向完全贯穿拉伸切除
- `extrude_cut_blind(doc, sk_name, depth_mm, flip_dir=False)`: 给定深度拉伸切除（单位 mm）
- `revolve_boss(doc, sk_name, angle_deg=360.0)`: 绕草图中心线旋转凸台

CRITICAL SolidWorks 2025/2026 COM 规则：
1. 所有草图绘制坐标单位均为 **米（mm / 1000.0）**！
2. 严禁直接调用无参 COM 属性加括号（如 `doc.EditRebuild3()` 会报 `'bool' object is not callable`），必须用 `unwrap(doc.EditRebuild3)`！
3. 草图绘制完必须调用 `sm.InsertSketch(True)` 退出草图，再调用 `extrude_boss` / `revolve_boss` / `extrude_cut_through_all`。
4. 旋转特征必须在草图内用 `sm.CreateCenterLine(...)` 画一条中心线作为旋转轴，且轮廓严格位于中心线一侧不自交。
5. 只输出纯 Python 代码到 `python_code` 字段，不要包含 markdown 代码块标记。
"""

QA_SYSTEM_PROMPT = """你是机械工程图质量审核专家。
你将同时看到两张图片：
- 图片 1：原始扫描机械蓝图（参考标准）
- 图片 2：由 SolidWorks 自动生成的新国标工程图（待检图纸）

请逐项核对并给出客观的中文质量评审报告：
1. 主体几何形状、孔数/孔位、键槽、带槽数、阶梯结构是否与原图一致；
2. 关键尺寸、公差（如 H7、js9、±0.40）、螺纹规格、板厚是否准确且无遗漏；
3. 视图排布、标注文字与视图标题之间是否存在明显遮挡/重叠；
4. 标题栏（图号、名称、材料、重量、比例）和技术要求是否完整。

若存在致命几何错误（如漏孔、尺寸数量级错误、槽数不对），`passed` 必须为 `false`，并在 `issues` 中给出明确修复建议。
"""


class GeminiBlueprintAgent:
    """Wrapper around the current official google-genai Interactions API."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg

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

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb=None,
    ) -> tuple[BlueprintSpec, int]:
        """
        Analyze a blueprint image via Gemini Interactions API.
        Returns (BlueprintSpec, final_applied_rotation_cw_deg).
        """
        client = self._build_client()
        applied_rot = current_rotation_deg % 360

        def _call_once(rot_deg: int, stage: str) -> BlueprintSpec:
            if progress_cb:
                progress_cb(stage)
            b64, mime = image_to_base64_png(image_path, rotation_cw_deg=rot_deg)
            hint_lines = []
            if bom_hint:
                hint_lines.append(
                    f"BOM/CAD 参考信息（以图纸实标为准）：图号={bom_hint.get('drawing_number','')}, "
                    f"名称={bom_hint.get('part_name','')}, 材料={bom_hint.get('material','')}, "
                    f"件数={bom_hint.get('qty','')}, 净重={bom_hint.get('weight_kg','')}kg。"
                )
                if bom_hint.get("vector_summary"):
                    hint_lines.append(f"CAD 矢量解析摘要：{bom_hint['vector_summary']}")
            prompt = (
                "请完整、严谨地识别这张机械蓝图，提取标题栏信息和全部精确几何尺寸、公差、粗糙度与技术要求，"
                "按 JSON Schema 输出结构化建模规格。\n" + "\n".join(hint_lines)
            )
            interaction = client.interactions.create(
                model=self.cfg.gemini_model,
                system_instruction=BLUEPRINT_SYSTEM_PROMPT,
                input=[
                    {"type": "text", "text": prompt},
                    {
                        "type": "image",
                        "data": b64,
                        "mime_type": mime,
                        "resolution": self.cfg.media_resolution,
                    },
                ],
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": BlueprintSpec.model_json_schema(),
                },
                generation_config={
                    "thinking_level": self.cfg.thinking_level,
                },
            )
            return BlueprintSpec.model_validate_json(interaction.output_text)

        spec = _call_once(applied_rot, "Gemini读取蓝图尺寸中...")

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
            text_parts.append(
                f"\n上一次脚本执行失败，请修复报错并重新输出完整可执行的 python_code。\n"
                f"上一次代码：\n{previous_code}\n\n报错信息：\n{previous_error}"
            )
        else:
            text_parts.append("\n请生成在 SolidWorks 2025/2026 中准确建模的完整 Python 脚本。")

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

        interaction = client.interactions.create(
            model=self.cfg.gemini_model,
            system_instruction=CUSTOM_SCRIPT_SYSTEM_PROMPT,
            input=inputs,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": CustomScriptResponse.model_json_schema(),
            },
            generation_config={"thinking_level": self.cfg.thinking_level},
        )
        return CustomScriptResponse.model_validate_json(interaction.output_text)

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb=None,
    ) -> QAReport:
        """Visually compare the original scanned blueprint against the generated SolidWorks drawing."""
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        client = self._build_client()
        orig_b64, orig_mime = image_to_base64_png(orig_image_path, rotation_cw_deg=orig_rotation_deg, max_side=2000)
        gen_b64, gen_mime = image_to_base64_png(generated_drw_png_path, rotation_cw_deg=0, max_side=2000)

        ctx = ""
        if spec:
            ctx = f"参考规格：图号 {spec.drawing_number}，名称 {spec.part_name}，材料 {spec.material}，重量 {spec.blueprint_weight_kg}kg。"

        interaction = client.interactions.create(
            model=self.cfg.qa_model or self.cfg.gemini_model,
            system_instruction=QA_SYSTEM_PROMPT,
            input=[
                {"type": "text", "text": f"请对比图片1（原蓝图）与图片2（SolidWorks生成工程图）。{ctx}"},
                {"type": "image", "data": orig_b64, "mime_type": orig_mime, "resolution": "high"},
                {"type": "image", "data": gen_b64, "mime_type": gen_mime, "resolution": "high"},
            ],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": QAReport.model_json_schema(),
            },
            generation_config={"thinking_level": "medium"},
        )
        return QAReport.model_validate_json(interaction.output_text)
